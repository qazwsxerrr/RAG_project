package com.enterprise.rag.admin;

import com.enterprise.rag.admin.identity.RedisRevocationSync;
import com.enterprise.rag.admin.mapper.IdentityMapper;
import com.enterprise.rag.admin.mapper.IdentityMapper.UserRecord;
import com.enterprise.rag.admin.web.AuthController;
import org.junit.jupiter.api.AfterEach;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.springframework.mock.web.MockHttpServletRequest;
import org.springframework.mock.web.MockHttpServletResponse;
import org.springframework.security.oauth2.client.OAuth2AuthorizedClient;
import org.springframework.security.oauth2.client.OAuth2AuthorizedClientManager;
import org.springframework.security.oauth2.client.authentication.OAuth2AuthenticationToken;
import org.springframework.security.oauth2.client.oidc.userinfo.OidcUserService;
import org.springframework.security.oauth2.core.OAuth2AccessToken;
import org.springframework.security.oauth2.core.OAuth2AuthenticationException;
import org.springframework.security.oauth2.core.OAuth2Error;
import org.springframework.security.oauth2.core.oidc.user.OidcUser;
import org.springframework.security.oauth2.jwt.Jwt;
import org.springframework.security.oauth2.jwt.NimbusJwtDecoder;
import org.springframework.test.util.ReflectionTestUtils;
import org.springframework.web.server.ResponseStatusException;

import java.time.Instant;
import java.util.*;

import static org.junit.jupiter.api.Assertions.*;

/** 真实 Keycloak PKCE 联调、极简身份 JWT 签发、会话吊销和故障注入测试。 */
class OidcIntegrationTest {
    private OidcTestSupport support;

    @BeforeEach
    void setUp() throws Exception {
        support = new OidcTestSupport();
    }

    @AfterEach
    void tearDown() {
        if (support != null) support.close();
    }

    @Test
    void realKeycloakPkceLiveRefreshAndRevocationFlow() throws Exception {
        OidcTestSupport.RealKeycloakSession session = support.loginViaRealKeycloakPkce("developer", "Rag@123456");
        String externalSub = session.oidcUser().getSubject();
        OidcTestSupport.UserStateSnapshot snapshot = support.snapshotUserState(externalSub);
        UserRecord beforeRecord = support.identityMapper
                .findUser(IdentityMapper.DEFAULT_TENANT_ID, "oidc:corp-sso", externalSub)
                .orElseThrow();
        String userIdStr = beforeRecord.id().toString();

        try {
            support.jdbcTemplate.update("UPDATE sys_users SET is_active = TRUE WHERE id = ?", beforeRecord.id());
            support.redisRevocationSync.clearUserRevoked(userIdStr);

            Map<String, Object> tokenResp = support.authController.exchangeToken(
                    session.oidcUser(), session.authToken(), session.request(), session.response()
            );
            Jwt decoded = NimbusJwtDecoder.withPublicKey(support.rsaKey.toRSAPublicKey()).build()
                    .decode((String) tokenResp.get("access_token"));
            assertEquals(userIdStr, decoded.getSubject());
            assertEquals(1, ((Number) decoded.getClaim("cv")).intValue());
            assertEquals("default_tenant", decoded.getClaim("tenant_id"));
            assertNull(decoded.getClaim("role_assignments"), "极简身份 JWT 不再冗余携带 role_assignments");
            assertNull(decoded.getClaim("roles"));
            assertNull(decoded.getClaim("perms"));

            OidcTestSupport.revokeTokenInRealKeycloak(session.accessToken(), "access_token");
            OidcTestSupport.revokeTokenInRealKeycloak(session.refreshToken(), "refresh_token");

            ResponseStatusException ex = assertThrows(ResponseStatusException.class,
                    () -> support.authController.exchangeToken(
                            session.oidcUser(), session.authToken(), session.request(), session.response()
                    ));
            assertEquals(401, ex.getStatusCode().value());
            assertNull(session.request().getSession(false));
            assertFalse(support.redisRevocationSync.isUserRevoked(userIdStr));
            assertNotNull(support.stringRedisTemplate.opsForValue().get(RedisRevocationSync.PERM_CHANGED_KEY_PREFIX + userIdStr));

            long preRevokeMs = System.currentTimeMillis() - 5;
            support.redisRevocationSync.markUserRevoked(userIdStr, 600);
            OidcTestSupport.RealKeycloakSession reloginSession = support.loginViaRealKeycloakPkce("developer", "Rag@123456");
            Map<String, Object> reloginTokenResp = support.authController.exchangeToken(
                    reloginSession.oidcUser(), reloginSession.authToken(), reloginSession.request(), reloginSession.response()
            );
            String reloginJwtStr = (String) reloginTokenResp.get("access_token");
            assertNotNull(reloginJwtStr);
            assertFalse(support.redisRevocationSync.isUserRevoked(userIdStr));
            long permChangedAfterClear = support.redisRevocationSync.getPermissionChangedAtMs(userIdStr);
            assertTrue(permChangedAfterClear > preRevokeMs);
            Jwt reloginDecoded = NimbusJwtDecoder.withPublicKey(support.rsaKey.toRSAPublicKey()).build().decode(reloginJwtStr);
            Long reloginIatMs = reloginDecoded.getClaim("iat_ms");
            assertNotNull(reloginIatMs);
            assertTrue(reloginIatMs > permChangedAfterClear);
        } finally {
            support.restoreUserState(snapshot);
        }
    }

    @Test
    void multiDeptStaffRealKeycloakPkceSyncsBothDepartmentsAndIssuesMinimalJwt() throws Exception {
        OidcTestSupport.RealKeycloakSession session = support.loginViaRealKeycloakPkce("multi_dept_staff", "Rag@123456");
        String externalSub = session.oidcUser().getSubject();
        OidcTestSupport.UserStateSnapshot snapshot = support.snapshotUserState(externalSub);
        try {
            Map<String, Object> tokResp = support.authController.exchangeToken(
                    session.oidcUser(), session.authToken(), session.request(), session.response()
            );
            Jwt decoded = NimbusJwtDecoder.withPublicKey(support.rsaKey.toRSAPublicKey()).build()
                    .decode((String) tokResp.get("access_token"));
            assertEquals(1, ((Number) decoded.getClaim("cv")).intValue());
            assertNull(decoded.getClaim("role_assignments"));

            UUID uid = UUID.fromString(decoded.getSubject());
            List<String> syncedPaths = support.identityMapper
                    .listPersistedUserDepartments(IdentityMapper.DEFAULT_TENANT_ID, uid)
                    .stream().map(IdentityMapper.UserDepartmentRecord::deptPath).toList();
            assertTrue(syncedPaths.contains("/总公司/研发中心/技术部"));
            assertTrue(syncedPaths.contains("/总公司/职能中心/人事行政部"));
        } finally {
            support.restoreUserState(snapshot);
        }
    }

    @Test
    void transientIdpErrorReturns503WithoutRevokingUser() {
        String extId = "emp-transient-" + UUID.randomUUID();
        support.createdExternalIds.add(extId);
        UUID userId = UUID.randomUUID();
        support.jdbcTemplate.update(
                "INSERT INTO sys_users (id, tenant_id, external_id, id_source, real_name, is_active, position_code, authz_version) " +
                "VALUES (?, 'default_tenant', ?, 'oidc:corp-sso', '瞬时异常测试员', TRUE, 'STAFF', 1)",
                userId, extId
        );
        support.touchedRedisUserIds.add(userId.toString());

        OidcUser oidcUser = AuthTestSupport.buildOidcUser(
                extId, "瞬时异常测试员", "/总公司/研发中心/技术部", null, null, "STAFF");
        OAuth2AuthorizedClientManager failingManager = authorizeRequest -> {
            throw new OAuth2AuthenticationException(new OAuth2Error("temporarily_unavailable", "503 Service Unavailable", null));
        };
        AuthController transientController = new AuthController(
                support.userMappingService, support.jwtEncoder, support.rsaKey,
                support.publicJwkSet, support.mockEnv, failingManager, support.oidcUserService, support.redisRevocationSync
        );
        OAuth2AuthenticationToken authToken = new OAuth2AuthenticationToken(oidcUser, oidcUser.getAuthorities(), "corp-sso");
        MockHttpServletRequest req = new MockHttpServletRequest();
        req.getSession(true);
        MockHttpServletResponse resp = new MockHttpServletResponse();

        ResponseStatusException ex = assertThrows(ResponseStatusException.class,
                () -> transientController.exchangeToken(oidcUser, authToken, req, resp));
        assertEquals(503, ex.getStatusCode().value());
        assertFalse(support.redisRevocationSync.isUserRevoked(userId.toString()));
    }

    @Test
    void positionChangeWritesMillisecondPermChangedAndNewTokenIatMsExceedsIt() throws Exception {
        String extId = "emp-perm-ms-" + UUID.randomUUID();
        support.createdExternalIds.add(extId);
        UUID userId = UUID.randomUUID();
        support.jdbcTemplate.update(
                "INSERT INTO sys_users (id, tenant_id, external_id, id_source, real_name, is_active, position_code, authz_version) " +
                "VALUES (?, 'default_tenant', ?, 'oidc:corp-sso', '毫秒边界测试员', TRUE, 'STAFF', 1)",
                userId, extId
        );
        support.touchedRedisUserIds.add(userId.toString());

        OidcUser initialUser = AuthTestSupport.buildOidcUser(
                extId, "毫秒边界测试员", "/总公司/研发中心/技术部", null, null, "STAFF");
        OidcUser promotedUser = AuthTestSupport.buildOidcUser(
                extId, "毫秒边界测试员", "/总公司/研发中心/技术部", null, null, "MANAGER");

        OAuth2AuthorizedClientManager passthroughManager = authorizeRequest -> new OAuth2AuthorizedClient(
                support.corpSsoRegistration, extId,
                new OAuth2AccessToken(OAuth2AccessToken.TokenType.BEARER, "fake-access", Instant.now(), Instant.now().plusSeconds(300)),
                null
        );
        OidcUserService fixedUserService = new OidcUserService() {
            @Override
            public OidcUser loadUser(org.springframework.security.oauth2.client.oidc.userinfo.OidcUserRequest userRequest) {
                return promotedUser;
            }
        };
        AuthController controller = new AuthController(
                support.userMappingService, support.jwtEncoder, support.rsaKey,
                support.publicJwkSet, support.mockEnv, passthroughManager, fixedUserService, support.redisRevocationSync
        );
        ReflectionTestUtils.setField(controller, "jwtIssuer", "rag-admin");
        ReflectionTestUtils.setField(controller, "jwtAudience", "rag-engine");
        ReflectionTestUtils.setField(controller, "jwtTtlMinutes", 10);

        OAuth2AuthenticationToken authToken = new OAuth2AuthenticationToken(initialUser, initialUser.getAuthorities(), "corp-sso");
        MockHttpServletRequest req = new MockHttpServletRequest();
        req.getSession(true);
        MockHttpServletResponse resp = new MockHttpServletResponse();

        Map<String, Object> tokenResp = controller.exchangeToken(initialUser, authToken, req, resp);
        Jwt decoded = NimbusJwtDecoder.withPublicKey(support.rsaKey.toRSAPublicKey()).build()
                .decode((String) tokenResp.get("access_token"));

        String rawChanged = support.stringRedisTemplate.opsForValue().get(RedisRevocationSync.PERM_CHANGED_KEY_PREFIX + userId);
        assertNotNull(rawChanged);
        long changedMs = Long.parseLong(rawChanged);
        Long iatMs = decoded.getClaim("iat_ms");
        assertNotNull(iatMs);
        assertTrue(iatMs > changedMs);
    }

    @Test
    void missingOidcSessionFailsFastWithoutFallback() {
        MockHttpServletRequest req = new MockHttpServletRequest();
        req.getSession(true);
        MockHttpServletResponse resp = new MockHttpServletResponse();
        OidcUser dummy = AuthTestSupport.buildOidcUser("emp-no-auth", "测试", "/总公司/研发中心/技术部", null, null, "STAFF");

        ResponseStatusException ex = assertThrows(ResponseStatusException.class,
                () -> support.authController.exchangeToken(dummy, null, req, resp));
        assertEquals(401, ex.getStatusCode().value());
        assertNull(req.getSession(false));
    }
}
