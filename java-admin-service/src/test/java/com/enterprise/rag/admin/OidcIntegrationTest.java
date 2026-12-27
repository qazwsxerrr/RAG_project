package com.enterprise.rag.admin;

import com.enterprise.rag.admin.config.SecurityConfig;
import com.enterprise.rag.admin.identity.RedisRevocationSync;
import com.enterprise.rag.admin.mapper.IdentityMapper;
import com.enterprise.rag.admin.mapper.IdentityMapper.UserRecord;
import com.enterprise.rag.admin.web.AuthController;
import com.sun.net.httpserver.HttpServer;
import org.junit.jupiter.api.AfterEach;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.springframework.mock.web.MockHttpServletRequest;
import org.springframework.mock.web.MockHttpServletResponse;
import org.springframework.mock.web.MockHttpSession;
import org.springframework.security.oauth2.client.OAuth2AuthorizedClient;
import org.springframework.security.oauth2.client.OAuth2AuthorizedClientManager;
import org.springframework.security.oauth2.client.authentication.OAuth2AuthenticationToken;
import org.springframework.security.oauth2.client.oidc.userinfo.OidcUserRequest;
import org.springframework.security.oauth2.client.oidc.userinfo.OidcUserService;
import org.springframework.security.oauth2.client.registration.ClientRegistration;
import org.springframework.security.oauth2.core.AuthorizationGrantType;
import org.springframework.security.oauth2.core.OAuth2AccessToken;
import org.springframework.security.oauth2.core.OAuth2AuthenticationException;
import org.springframework.security.oauth2.core.OAuth2AuthorizationException;
import org.springframework.security.oauth2.core.OAuth2Error;
import org.springframework.security.oauth2.core.oidc.OidcIdToken;
import org.springframework.security.oauth2.core.oidc.OidcUserInfo;
import org.springframework.security.oauth2.core.oidc.user.DefaultOidcUser;
import org.springframework.security.oauth2.core.oidc.user.OidcUser;
import org.springframework.security.oauth2.jwt.Jwt;
import org.springframework.security.oauth2.jwt.NimbusJwtDecoder;
import org.springframework.test.util.ReflectionTestUtils;
import org.springframework.web.server.ResponseStatusException;

import java.io.OutputStream;
import java.net.InetSocketAddress;
import java.net.ServerSocket;
import java.nio.charset.StandardCharsets;
import java.time.Instant;
import java.util.*;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.Executors;
import java.util.concurrent.Future;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicInteger;
import java.util.concurrent.atomic.AtomicReference;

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
                "INSERT INTO sys_users (id, tenant_id, external_id, id_source, real_name, is_active, position_code, authz_version, created_at) " +
                "VALUES (?, 'default_tenant', ?, 'oidc:corp-sso', '瞬时异常测试员', TRUE, 'STAFF', 1, NOW())",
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
                "INSERT INTO sys_users (id, tenant_id, external_id, id_source, real_name, is_active, position_code, authz_version, created_at) " +
                "VALUES (?, 'default_tenant', ?, 'oidc:corp-sso', '毫秒边界测试员', TRUE, 'STAFF', 1, NOW())",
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

    @Test
    void restClientUserInfoValidatesSubConflictAndMapsTransientErrors() throws Exception {
        String extId = "emp-rc-userinfo-" + UUID.randomUUID();
        support.createdExternalIds.add(extId);
        UUID userId = UUID.randomUUID();
        support.jdbcTemplate.update(
                "INSERT INTO sys_users (id, tenant_id, external_id, id_source, real_name, is_active, position_code, authz_version, created_at) " +
                "VALUES (?, 'default_tenant', ?, 'oidc:corp-sso', 'RestClient测试员', TRUE, 'STAFF', 1, NOW())",
                userId, extId
        );
        support.touchedRedisUserIds.add(userId.toString());

        AtomicInteger statusRef = new AtomicInteger(200);
        AtomicReference<String> bodyRef = new AtomicReference<>(
                "{\"sub\":\"" + extId + "\",\"preferred_username\":\"最新姓名\","
                        + "\"dept_paths\":[\"/总公司/研发中心/技术部\",\"/总公司/职能中心/财务部\"],"
                        + "\"dept_path\":\"/总公司/研发中心/技术部\",\"position_code\":\"STAFF\"}"
        );

        HttpServer server = HttpServer.create(new InetSocketAddress("127.0.0.1", 0), 0);
        server.createContext("/userinfo", exchange -> {
            byte[] payload = bodyRef.get().getBytes(StandardCharsets.UTF_8);
            exchange.getResponseHeaders().add("Content-Type", "application/json");
            exchange.sendResponseHeaders(statusRef.get(), payload.length);
            try (OutputStream os = exchange.getResponseBody()) {
                os.write(payload);
            }
        });
        server.start();
        try {
            String baseUrl = "http://127.0.0.1:" + server.getAddress().getPort();
            ClientRegistration reg = ClientRegistration.withRegistrationId("corp-sso")
                    .clientId("rag-admin-service")
                    .clientSecret("rag-admin-secret")
                    .authorizationGrantType(AuthorizationGrantType.AUTHORIZATION_CODE)
                    .redirectUri("http://localhost:8080/login/oauth2/code/corp-sso")
                    .scope("openid", "profile")
                    .authorizationUri(baseUrl + "/auth")
                    .tokenUri(baseUrl + "/token")
                    .userInfoUri(baseUrl + "/userinfo")
                    .userNameAttributeName("preferred_username")
                    .build();
            OAuth2AccessToken accessToken = new OAuth2AccessToken(
                    OAuth2AccessToken.TokenType.BEARER, "mock-at", Instant.now(), Instant.now().plusSeconds(300),
                    Set.of("openid", "profile"));
            OidcIdToken idToken = new OidcIdToken(
                    "mock-id-tok", Instant.now(), Instant.now().plusSeconds(300),
                    Map.of("sub", extId, "preferred_username", "旧姓名"));
            OidcUser initialUser = AuthTestSupport.buildOidcUser(
                    extId, "旧姓名", "/总公司/研发中心/技术部", null, null, "STAFF");
            OidcUserService userService = new SecurityConfig().oidcUserService();

            // 1. 正常拉取最新多部门声明
            OidcUser loaded = userService.loadUser(new OidcUserRequest(reg, accessToken, idToken));
            assertEquals(List.of("/总公司/研发中心/技术部", "/总公司/职能中心/财务部"),
                    com.enterprise.rag.admin.identity.UserMappingService.extractDeptPaths(loaded));

            OAuth2AuthorizedClientManager manager = r -> new OAuth2AuthorizedClient(reg, extId, accessToken, null);
            AuthController controller = new AuthController(
                    support.userMappingService, support.jwtEncoder, support.rsaKey,
                    support.publicJwkSet, support.mockEnv, manager, userService, support.redisRevocationSync
            );
            OAuth2AuthenticationToken authToken = new OAuth2AuthenticationToken(initialUser, initialUser.getAuthorities(), "corp-sso");

            // 2. HTTP 503 -> 暂态错误返回 503 且不封禁账号
            statusRef.set(503);
            bodyRef.set("{\"error\":\"temporarily_unavailable\"}");
            MockHttpServletRequest req503 = new MockHttpServletRequest();
            req503.getSession(true);
            ResponseStatusException ex503 = assertThrows(ResponseStatusException.class,
                    () -> controller.exchangeToken(initialUser, authToken, req503, new MockHttpServletResponse()));
            assertEquals(503, ex503.getStatusCode().value());
            assertFalse(support.redisRevocationSync.isUserRevoked(userId.toString()));

            // 3. sub 不一致 -> OAuth2AuthenticationException 且换票返回 401 并销毁会话
            statusRef.set(200);
            bodyRef.set("{\"sub\":\"attacker-other-sub\",\"preferred_username\":\"伪造\"}");
            assertThrows(OAuth2AuthenticationException.class,
                    () -> userService.loadUser(new OidcUserRequest(reg, accessToken, idToken)));
            MockHttpServletRequest reqSub = new MockHttpServletRequest();
            reqSub.getSession(true);
            ResponseStatusException exSub = assertThrows(ResponseStatusException.class,
                    () -> controller.exchangeToken(initialUser, authToken, reqSub, new MockHttpServletResponse()));
            assertEquals(401, exSub.getStatusCode().value());
            assertNull(reqSub.getSession(false));

            // 4. 连接拒绝 (IOException) -> 暂态错误返回 503 且不封禁账号
            int closedPort;
            try (ServerSocket ss = new ServerSocket(0)) {
                closedPort = ss.getLocalPort();
            }
            ClientRegistration downReg = ClientRegistration.withClientRegistration(reg)
                    .userInfoUri("http://127.0.0.1:" + closedPort + "/userinfo")
                    .build();
            AuthController downController = new AuthController(
                    support.userMappingService, support.jwtEncoder, support.rsaKey,
                    support.publicJwkSet, support.mockEnv,
                    r -> new OAuth2AuthorizedClient(downReg, extId, accessToken, null),
                    userService, support.redisRevocationSync
            );
            MockHttpServletRequest reqDown = new MockHttpServletRequest();
            reqDown.getSession(true);
            ResponseStatusException exDown = assertThrows(ResponseStatusException.class,
                    () -> downController.exchangeToken(initialUser, authToken, reqDown, new MockHttpServletResponse()));
            assertEquals(503, exDown.getStatusCode().value());
            assertFalse(support.redisRevocationSync.isUserRevoked(userId.toString()));
        } finally {
            server.stop(0);
        }
    }

    @Test
    void concurrentSessionRefreshPreventsResurrectionAndLeaksNoLocks() throws Exception {
        String extId = "emp-lock-race-" + UUID.randomUUID();
        support.createdExternalIds.add(extId);
        UUID userId = UUID.randomUUID();
        support.jdbcTemplate.update(
                "INSERT INTO sys_users (id, tenant_id, external_id, id_source, real_name, is_active, position_code, authz_version, created_at) " +
                "VALUES (?, 'default_tenant', ?, 'oidc:corp-sso', '锁竞态测试员', TRUE, 'STAFF', 1, NOW())",
                userId, extId
        );
        support.touchedRedisUserIds.add(userId.toString());

        OidcUser oidcUser = AuthTestSupport.buildOidcUser(
                extId, "锁竞态测试员", "/总公司/研发中心/技术部", null, null, "STAFF");
        OAuth2AuthenticationToken authToken = new OAuth2AuthenticationToken(oidcUser, oidcUser.getAuthorities(), "corp-sso");

        AtomicInteger authorizeCalls = new AtomicInteger();
        CountDownLatch t1HoldingLock = new CountDownLatch(1);
        CountDownLatch releaseT1 = new CountDownLatch(1);
        OAuth2AuthorizedClientManager invalidGrantManager = req -> {
            authorizeCalls.incrementAndGet();
            t1HoldingLock.countDown();
            try {
                releaseT1.await(5, TimeUnit.SECONDS);
            } catch (InterruptedException e) {
                Thread.currentThread().interrupt();
            }
            throw new OAuth2AuthorizationException(new OAuth2Error("invalid_grant", "revoked", null));
        };

        AuthController controller = new AuthController(
                support.userMappingService, support.jwtEncoder, support.rsaKey,
                support.publicJwkSet, support.mockEnv, invalidGrantManager, support.oidcUserService, support.redisRevocationSync
        );

        MockHttpSession sharedSession = new MockHttpSession();
        MockHttpServletRequest req1 = new MockHttpServletRequest();
        req1.setSession(sharedSession);
        MockHttpServletRequest req2 = new MockHttpServletRequest();
        req2.setSession(sharedSession);

        var pool = Executors.newFixedThreadPool(2);
        try {
            Future<Integer> f1 = pool.submit(() -> {
                try {
                    controller.exchangeToken(oidcUser, authToken, req1, new MockHttpServletResponse());
                    return 200;
                } catch (ResponseStatusException ex) {
                    return ex.getStatusCode().value();
                }
            });
            assertTrue(t1HoldingLock.await(5, TimeUnit.SECONDS));

            Future<Integer> f2 = pool.submit(() -> {
                try {
                    controller.exchangeToken(oidcUser, authToken, req2, new MockHttpServletResponse());
                    return 200;
                } catch (ResponseStatusException ex) {
                    return ex.getStatusCode().value();
                }
            });

            // 等待线程 2 抵达会话锁并注册等待者引用计数，然后放行线程 1 销毁会话
            Map<?, ?> locksMap = (Map<?, ?>) ReflectionTestUtils.getField(controller, "sessionRefreshLocks");
            assertNotNull(locksMap);
            long deadline = System.currentTimeMillis() + 3000;
            while (System.currentTimeMillis() < deadline) {
                Object entry = locksMap.get(sharedSession.getId());
                if (entry != null && ((Integer) ReflectionTestUtils.getField(entry, "refs")) >= 2) {
                    break;
                }
                Thread.sleep(10);
            }
            releaseT1.countDown();

            assertEquals(401, f1.get(5, TimeUnit.SECONDS));
            assertEquals(401, f2.get(5, TimeUnit.SECONDS));
            assertEquals(1, authorizeCalls.get(), "等待线程获锁后应立即识别会话已销毁，不得再次请求 IdP");
            assertEquals(0, locksMap.size(), "并发刷新结束后 sessionRefreshLocks 必须零泄漏");
        } finally {
            pool.shutdownNow();
        }
    }

    @Test
    void concurrentLogoutAndExternalInvalidationDuringRefreshAbortTokenIssuance() throws Exception {
        String extId = "emp-logout-race-" + UUID.randomUUID();
        support.createdExternalIds.add(extId);
        UUID userId = UUID.randomUUID();
        support.jdbcTemplate.update(
                "INSERT INTO sys_users (id, tenant_id, external_id, id_source, real_name, is_active, position_code, authz_version, created_at) " +
                "VALUES (?, 'default_tenant', ?, 'oidc:corp-sso', '并发登出测试员', TRUE, 'STAFF', 1, NOW())",
                userId, extId
        );
        support.touchedRedisUserIds.add(userId.toString());

        OidcUser initialUser = AuthTestSupport.buildOidcUser(
                extId, "并发登出测试员", "/总公司/研发中心/技术部", null, null, "STAFF");
        OidcUser refreshedUser = AuthTestSupport.buildOidcUser(
                extId, "应被拦截的新姓名", "/总公司/研发中心/技术部", null, null, "MANAGER");
        OAuth2AuthenticationToken authToken = new OAuth2AuthenticationToken(initialUser, initialUser.getAuthorities(), "corp-sso");
        OAuth2AuthorizedClientManager passthroughManager = r -> new OAuth2AuthorizedClient(
                support.corpSsoRegistration, extId,
                new OAuth2AccessToken(OAuth2AccessToken.TokenType.BEARER, "fake-at", Instant.now(), Instant.now().plusSeconds(300)),
                null
        );

        AtomicReference<CountDownLatch> inLoadUserRef = new AtomicReference<>(new CountDownLatch(1));
        AtomicReference<CountDownLatch> releaseLoadUserRef = new AtomicReference<>(new CountDownLatch(1));
        OidcUserService blockingUserService = new OidcUserService() {
            @Override
            public OidcUser loadUser(OidcUserRequest userRequest) {
                inLoadUserRef.get().countDown();
                try {
                    releaseLoadUserRef.get().await(5, TimeUnit.SECONDS);
                } catch (InterruptedException e) {
                    Thread.currentThread().interrupt();
                }
                return refreshedUser;
            }
        };

        AuthController controller = new AuthController(
                support.userMappingService, support.jwtEncoder, support.rsaKey,
                support.publicJwkSet, support.mockEnv, passthroughManager, blockingUserService, support.redisRevocationSync
        );
        ReflectionTestUtils.setField(controller, "jwtIssuer", "rag-admin");
        ReflectionTestUtils.setField(controller, "jwtAudience", "rag-engine");
        ReflectionTestUtils.setField(controller, "jwtTtlMinutes", 10);
        ReflectionTestUtils.setField(controller, "oidcEndSessionUri", "http://localhost:8180/realms/enterprise-rag/protocol/openid-connect/logout");

        Map<?, ?> sessionLocks = (Map<?, ?>) ReflectionTestUtils.getField(controller, "sessionRefreshLocks");
        Map<?, ?> commitLocks = (Map<?, ?>) ReflectionTestUtils.getField(controller, "userCommitLocks");
        assertNotNull(sessionLocks);
        assertNotNull(commitLocks);

        var pool = Executors.newFixedThreadPool(2);
        try {
            // A1: 刷新期间并发登出
            MockHttpSession sharedSession = new MockHttpSession();
            MockHttpServletRequest reqToken = new MockHttpServletRequest();
            reqToken.setSession(sharedSession);
            MockHttpServletRequest reqLogout = new MockHttpServletRequest();
            reqLogout.setSession(sharedSession);

            Future<Integer> fToken = pool.submit(() -> {
                try {
                    controller.exchangeToken(initialUser, authToken, reqToken, new MockHttpServletResponse());
                    return 200;
                } catch (ResponseStatusException ex) {
                    return ex.getStatusCode().value();
                }
            });
            assertTrue(inLoadUserRef.get().await(5, TimeUnit.SECONDS));

            Future<Map<String, Object>> fLogout = pool.submit(
                    () -> controller.logout(initialUser, authToken, reqLogout, new MockHttpServletResponse())
            );
            long deadline = System.currentTimeMillis() + 3000;
            while (System.currentTimeMillis() < deadline) {
                Object entry = sessionLocks.get(sharedSession.getId());
                if (entry != null && ((Integer) ReflectionTestUtils.getField(entry, "refs")) >= 2) {
                    break;
                }
                Thread.sleep(10);
            }
            releaseLoadUserRef.get().countDown();

            assertEquals(401, fToken.get(5, TimeUnit.SECONDS), "刷新期间并发登出必须拦截签票并返回 401");
            Map<String, Object> logoutResp = fLogout.get(5, TimeUnit.SECONDS);
            assertEquals(200, logoutResp.get("code"));
            assertNull(reqLogout.getSession(false));
            assertEquals(0, sessionLocks.size());
            assertEquals(0, commitLocks.size());

            UserRecord afterLogout = support.identityMapper.findUserById(IdentityMapper.DEFAULT_TENANT_ID, userId).orElseThrow();
            assertEquals("STAFF", afterLogout.positionCode());
            assertEquals("并发登出测试员", afterLogout.realName());

            // A2: 刷新期间外部直接使会话失效
            inLoadUserRef.set(new CountDownLatch(1));
            releaseLoadUserRef.set(new CountDownLatch(1));
            MockHttpSession extSession = new MockHttpSession();
            MockHttpServletRequest reqExt = new MockHttpServletRequest();
            reqExt.setSession(extSession);

            Future<Integer> fExt = pool.submit(() -> {
                try {
                    controller.exchangeToken(initialUser, authToken, reqExt, new MockHttpServletResponse());
                    return 200;
                } catch (ResponseStatusException ex) {
                    return ex.getStatusCode().value();
                }
            });
            assertTrue(inLoadUserRef.get().await(5, TimeUnit.SECONDS));
            extSession.invalidate();
            releaseLoadUserRef.get().countDown();

            assertEquals(401, fExt.get(5, TimeUnit.SECONDS), "刷新期间外部会话失效必须拦截签票并返回 401");
            assertEquals(0, sessionLocks.size());
            assertEquals(0, commitLocks.size());

            UserRecord afterExtInvalidate = support.identityMapper.findUserById(IdentityMapper.DEFAULT_TENANT_ID, userId).orElseThrow();
            assertEquals("STAFF", afterExtInvalidate.positionCode());
            assertEquals("并发登出测试员", afterExtInvalidate.realName());
        } finally {
            pool.shutdownNow();
        }
    }

    @Test
    void concurrentOutOfOrderRefreshRejectsStaleManagerOverwrite() throws Exception {
        String extId = "emp-ooo-race-" + UUID.randomUUID();
        support.createdExternalIds.add(extId);
        UUID userId = UUID.randomUUID();
        support.jdbcTemplate.update(
                "INSERT INTO sys_users (id, tenant_id, external_id, id_source, real_name, is_active, position_code, authz_version, created_at) " +
                "VALUES (?, 'default_tenant', ?, 'oidc:corp-sso', '乱序测试主管', TRUE, 'MANAGER', 1, NOW())",
                userId, extId
        );
        support.touchedRedisUserIds.add(userId.toString());

        OidcUser staleManagerUser = AuthTestSupport.buildOidcUser(
                extId, "乱序测试主管", "/总公司/研发中心/技术部", null, null, "MANAGER");
        OidcUser downgradedStaffUser = AuthTestSupport.buildOidcUser(
                extId, "乱序测试主管", "/总公司/研发中心/技术部", null, null, "STAFF");
        OAuth2AuthenticationToken authToken = new OAuth2AuthenticationToken(
                staleManagerUser, staleManagerUser.getAuthorities(), "corp-sso");

        AtomicReference<CountDownLatch> inLoadUserARef = new AtomicReference<>(new CountDownLatch(1));
        AtomicReference<CountDownLatch> releaseARef = new AtomicReference<>(new CountDownLatch(1));
        OidcUserService blockingManagerService = new OidcUserService() {
            @Override
            public OidcUser loadUser(OidcUserRequest userRequest) {
                if ("at-b-downgrade".equals(userRequest.getAccessToken().getTokenValue())) {
                    return downgradedStaffUser;
                }
                inLoadUserARef.get().countDown();
                try {
                    releaseARef.get().await(5, TimeUnit.SECONDS);
                } catch (InterruptedException e) {
                    Thread.currentThread().interrupt();
                }
                return staleManagerUser;
            }
        };

        OAuth2AuthorizedClientManager switchableManager = r -> {
            MockHttpServletRequest req = r.getAttribute(jakarta.servlet.http.HttpServletRequest.class.getName());
            String tag = req != null ? req.getHeader("X-Test-Tag") : null;
            if ("revoke".equals(tag)) {
                throw new OAuth2AuthorizationException(new OAuth2Error("invalid_grant", "revoked", null));
            }
            String tokenVal = "downgrade".equals(tag) ? "at-b-downgrade" : "at-a-stale";
            return new OAuth2AuthorizedClient(
                    support.corpSsoRegistration, extId,
                    new OAuth2AccessToken(OAuth2AccessToken.TokenType.BEARER, tokenVal, Instant.now(), Instant.now().plusSeconds(300)),
                    null
            );
        };
        AuthController controller = new AuthController(
                support.userMappingService, support.jwtEncoder, support.rsaKey,
                support.publicJwkSet, support.mockEnv, switchableManager, blockingManagerService, support.redisRevocationSync
        );
        ReflectionTestUtils.setField(controller, "jwtIssuer", "rag-admin");
        ReflectionTestUtils.setField(controller, "jwtAudience", "rag-engine");
        ReflectionTestUtils.setField(controller, "jwtTtlMinutes", 10);

        Map<?, ?> sessionLocks = (Map<?, ?>) ReflectionTestUtils.getField(controller, "sessionRefreshLocks");
        Map<?, ?> commitLocks = (Map<?, ?>) ReflectionTestUtils.getField(controller, "userCommitLocks");
        assertNotNull(sessionLocks);
        assertNotNull(commitLocks);

        var pool = Executors.newFixedThreadPool(2);
        try {
            // B1: 会话 A 拿到旧 MANAGER 挂起期间，会话 B 收到 invalid_grant 写入最新 perm_changed
            MockHttpServletRequest reqA1 = new MockHttpServletRequest();
            reqA1.setSession(new MockHttpSession());
            MockHttpServletRequest reqB1 = new MockHttpServletRequest();
            reqB1.setSession(new MockHttpSession());
            reqB1.addHeader("X-Test-Tag", "revoke");

            Future<Integer> fA1 = pool.submit(() -> {
                try {
                    controller.exchangeToken(staleManagerUser, authToken, reqA1, new MockHttpServletResponse());
                    return 200;
                } catch (ResponseStatusException ex) {
                    return ex.getStatusCode().value();
                }
            });
            assertTrue(inLoadUserARef.get().await(5, TimeUnit.SECONDS));

            ResponseStatusException revokeEx = assertThrows(ResponseStatusException.class,
                    () -> controller.exchangeToken(staleManagerUser, authToken, reqB1, new MockHttpServletResponse()));
            assertEquals(401, revokeEx.getStatusCode().value());
            assertTrue(support.redisRevocationSync.getPermissionChangedAtMs(userId.toString()) > 0);

            releaseARef.get().countDown();
            assertEquals(401, fA1.get(5, TimeUnit.SECONDS), "撤权后返回旧声明的会话 A 必须被拦截拒绝签票");
            assertEquals(0, sessionLocks.size());
            assertEquals(0, commitLocks.size());

            // B2: 会话 A 拿到旧 MANAGER 挂起期间，会话 B 降级为 STAFF 并先提交成功
            inLoadUserARef.set(new CountDownLatch(1));
            releaseARef.set(new CountDownLatch(1));
            MockHttpServletRequest reqA2 = new MockHttpServletRequest();
            reqA2.setSession(new MockHttpSession());
            MockHttpServletRequest reqB2 = new MockHttpServletRequest();
            reqB2.setSession(new MockHttpSession());
            reqB2.addHeader("X-Test-Tag", "downgrade");

            Future<Integer> fA2 = pool.submit(() -> {
                try {
                    controller.exchangeToken(staleManagerUser, authToken, reqA2, new MockHttpServletResponse());
                    return 200;
                } catch (ResponseStatusException ex) {
                    return ex.getStatusCode().value();
                }
            });
            assertTrue(inLoadUserARef.get().await(5, TimeUnit.SECONDS));

            Map<String, Object> respB2 = controller.exchangeToken(staleManagerUser, authToken, reqB2, new MockHttpServletResponse());
            Jwt jwtB2 = NimbusJwtDecoder.withPublicKey(support.rsaKey.toRSAPublicKey()).build()
                    .decode((String) respB2.get("access_token"));
            long permMsAfterB2 = support.redisRevocationSync.getPermissionChangedAtMs(userId.toString());
            assertTrue(((Long) jwtB2.getClaim("iat_ms")) > permMsAfterB2);

            releaseARef.get().countDown();
            assertEquals(401, fA2.get(5, TimeUnit.SECONDS), "降级提交后返回旧 MANAGER 声明的会话 A 必须返回 401");

            UserRecord finalRec = support.identityMapper.findUserById(IdentityMapper.DEFAULT_TENANT_ID, userId).orElseThrow();
            assertEquals("STAFF", finalRec.positionCode(), "PG 职级不得被乱序返回的旧 MANAGER 声明覆盖");
            assertEquals(0, sessionLocks.size());
            assertEquals(0, commitLocks.size());
        } finally {
            pool.shutdownNow();
        }
    }

    @Test
    void concurrentNoMutationRefreshRejectsEarlierStaleManagerPromotion() throws Exception {
        String extId = "emp-nomut-ooo-" + UUID.randomUUID();
        support.createdExternalIds.add(extId);
        UUID userId = UUID.randomUUID();
        String deptPath = "/总公司/研发中心/技术部";
        support.jdbcTemplate.update(
                "INSERT INTO sys_users (id, tenant_id, external_id, id_source, real_name, is_active, position_code, authz_version, created_at) " +
                "VALUES (?, 'default_tenant', ?, 'oidc:corp-sso', '无变更乱序测试员', TRUE, 'STAFF', 1, NOW())",
                userId, extId
        );
        support.identityMapper.syncIdpUserDepartments(
                IdentityMapper.DEFAULT_TENANT_ID, userId, List.of(deptPath), deptPath
        );
        support.touchedRedisUserIds.add(userId.toString());

        OidcUser initialStaffUser = AuthTestSupport.buildOidcUser(
                extId, "无变更乱序测试员", deptPath, null, null, "STAFF");
        OidcUser tempManagerUser = AuthTestSupport.buildOidcUser(
                extId, "无变更乱序测试员", deptPath, null, null, "MANAGER");
        OAuth2AuthenticationToken authToken = new OAuth2AuthenticationToken(
                initialStaffUser, initialStaffUser.getAuthorities(), "corp-sso");

        CountDownLatch inLoadUserA = new CountDownLatch(1);
        CountDownLatch releaseA = new CountDownLatch(1);
        OidcUserService blockingService = new OidcUserService() {
            @Override
            public OidcUser loadUser(OidcUserRequest userRequest) {
                if ("at-b-staff".equals(userRequest.getAccessToken().getTokenValue())) {
                    return initialStaffUser;
                }
                inLoadUserA.countDown();
                try {
                    releaseA.await(5, TimeUnit.SECONDS);
                } catch (InterruptedException e) {
                    Thread.currentThread().interrupt();
                }
                return tempManagerUser;
            }
        };

        OAuth2AuthorizedClientManager switchableManager = r -> {
            MockHttpServletRequest req = r.getAttribute(jakarta.servlet.http.HttpServletRequest.class.getName());
            String tag = req != null ? req.getHeader("X-Test-Tag") : null;
            String tokenVal = "staff".equals(tag) ? "at-b-staff" : "at-a-manager";
            return new OAuth2AuthorizedClient(
                    support.corpSsoRegistration, extId,
                    new OAuth2AccessToken(OAuth2AccessToken.TokenType.BEARER, tokenVal, Instant.now(), Instant.now().plusSeconds(300)),
                    null
            );
        };

        AuthController controller = new AuthController(
                support.userMappingService, support.jwtEncoder, support.rsaKey,
                support.publicJwkSet, support.mockEnv, switchableManager, blockingService, support.redisRevocationSync
        );
        ReflectionTestUtils.setField(controller, "jwtIssuer", "rag-admin");
        ReflectionTestUtils.setField(controller, "jwtAudience", "rag-engine");
        ReflectionTestUtils.setField(controller, "jwtTtlMinutes", 10);

        Map<?, ?> sessionLocks = (Map<?, ?>) ReflectionTestUtils.getField(controller, "sessionRefreshLocks");
        Map<?, ?> commitLocks = (Map<?, ?>) ReflectionTestUtils.getField(controller, "userCommitLocks");
        assertNotNull(sessionLocks);
        assertNotNull(commitLocks);

        MockHttpServletRequest reqA = new MockHttpServletRequest();
        reqA.setSession(new MockHttpSession());
        MockHttpServletRequest reqB = new MockHttpServletRequest();
        reqB.setSession(new MockHttpSession());
        reqB.addHeader("X-Test-Tag", "staff");

        var pool = Executors.newFixedThreadPool(2);
        try {
            Future<Integer> fA = pool.submit(() -> {
                try {
                    controller.exchangeToken(initialStaffUser, authToken, reqA, new MockHttpServletResponse());
                    return 200;
                } catch (ResponseStatusException ex) {
                    return ex.getStatusCode().value();
                }
            });
            assertTrue(inLoadUserA.await(5, TimeUnit.SECONDS));

            // 会话 B 以完全一致的 STAFF + 已同步部门提交，无任何权限变更标志
            Map<String, Object> respB = controller.exchangeToken(initialStaffUser, authToken, reqB, new MockHttpServletResponse());
            String tokenB = (String) respB.get("access_token");
            assertNotNull(tokenB);
            Jwt jwtB = NimbusJwtDecoder.withPublicKey(support.rsaKey.toRSAPublicKey()).build().decode(tokenB);
            assertEquals(userId.toString(), jwtB.getSubject());
            assertEquals(0L, support.redisRevocationSync.getPermissionChangedAtMs(userId.toString()),
                    "会话 B 为无变更刷新，不得写入 perm_changed 时间戳");

            releaseA.countDown();
            assertEquals(401, fA.get(5, TimeUnit.SECONDS), "无变更刷新先行提交后，迟到的早期 MANAGER 请求必须返回 401");

            UserRecord finalRec = support.identityMapper.findUserById(IdentityMapper.DEFAULT_TENANT_ID, userId).orElseThrow();
            assertEquals("STAFF", finalRec.positionCode(), "PG 职级不得被迟到的早期 MANAGER 声明覆盖");
            assertEquals(0, sessionLocks.size());
            assertEquals(0, commitLocks.size());
        } finally {
            pool.shutdownNow();
        }
    }

    @Test
    void crossTenantIdentityChangeDuringRefreshRejectedWithoutOverwritingTargetTenant() throws Exception {
        String extId = "emp-cross-tenant-" + UUID.randomUUID();
        support.createdExternalIds.add(extId);
        UUID userId = UUID.randomUUID();
        String deptPath = "/总公司/研发中心/技术部";
        support.jdbcTemplate.update(
                "INSERT INTO sys_users (id, tenant_id, external_id, id_source, real_name, is_active, position_code, authz_version, created_at) " +
                "VALUES (?, 'default_tenant', ?, 'oidc:corp-sso', '跨租户测试员', TRUE, 'STAFF', 1, NOW())",
                userId, extId
        );
        support.identityMapper.syncIdpUserDepartments(
                IdentityMapper.DEFAULT_TENANT_ID, userId, List.of(deptPath), deptPath
        );
        support.touchedRedisUserIds.add(userId.toString());

        OidcUser targetTenantStaffUser = AuthTestSupport.buildOidcUser(
                extId, "跨租户测试员", deptPath, null, null, "STAFF");
        // 缺失 tenant_id 时会回退至 default_tenant
        OidcUser fallbackDefaultManagerUser = AuthTestSupport.buildOidcUser(
                extId, "跨租户测试员", deptPath, null, null, "MANAGER");

        Map<String, Object> oldClaims = Map.of(
                "sub", extId,
                "preferred_username", "跨租户测试员",
                "tenant_id", "tenant_old",
                "dept_path", deptPath,
                "position_code", "STAFF"
        );
        OidcIdToken oldIdToken = new OidcIdToken(
                "old-tenant-id-token", Instant.now(), Instant.now().plusSeconds(3600), oldClaims);
        OidcUser tenantOldUser = new DefaultOidcUser(
                targetTenantStaffUser.getAuthorities(), oldIdToken, new OidcUserInfo(oldClaims), "preferred_username");

        Map<String, Object> explicitDefaultClaims = Map.of(
                "sub", extId,
                "preferred_username", "跨租户测试员",
                "tenant_id", IdentityMapper.DEFAULT_TENANT_ID,
                "dept_path", deptPath,
                "position_code", "MANAGER"
        );
        OidcIdToken explicitDefaultIdToken = new OidcIdToken(
                "explicit-default-id-token", Instant.now(), Instant.now().plusSeconds(3600), explicitDefaultClaims);
        OidcUser explicitDefaultManagerUser = new DefaultOidcUser(
                targetTenantStaffUser.getAuthorities(), explicitDefaultIdToken, new OidcUserInfo(explicitDefaultClaims), "preferred_username");

        OAuth2AuthenticationToken authTokenOld = new OAuth2AuthenticationToken(
                tenantOldUser, tenantOldUser.getAuthorities(), "corp-sso");
        OAuth2AuthenticationToken authTokenTarget = new OAuth2AuthenticationToken(
                targetTenantStaffUser, targetTenantStaffUser.getAuthorities(), "corp-sso");

        CountDownLatch inLoadUserA = new CountDownLatch(1);
        CountDownLatch releaseA = new CountDownLatch(1);
        OidcUserService switchableService = new OidcUserService() {
            @Override
            public OidcUser loadUser(OidcUserRequest userRequest) {
                String tok = userRequest.getAccessToken().getTokenValue();
                if ("at-b-staff".equals(tok)) {
                    return targetTenantStaffUser;
                }
                if ("at-direct-default".equals(tok)) {
                    return explicitDefaultManagerUser;
                }
                inLoadUserA.countDown();
                try {
                    releaseA.await(5, TimeUnit.SECONDS);
                } catch (InterruptedException e) {
                    Thread.currentThread().interrupt();
                }
                return fallbackDefaultManagerUser;
            }
        };

        OAuth2AuthorizedClientManager switchableManager = r -> {
            MockHttpServletRequest req = r.getAttribute(jakarta.servlet.http.HttpServletRequest.class.getName());
            String tag = req != null ? req.getHeader("X-Test-Tag") : null;
            String tokenVal = switch (tag == null ? "" : tag) {
                case "staff" -> "at-b-staff";
                case "direct-default" -> "at-direct-default";
                default -> "at-a-fallback-manager";
            };
            return new OAuth2AuthorizedClient(
                    support.corpSsoRegistration, extId,
                    new OAuth2AccessToken(OAuth2AccessToken.TokenType.BEARER, tokenVal, Instant.now(), Instant.now().plusSeconds(300)),
                    null
            );
        };

        AuthController controller = new AuthController(
                support.userMappingService, support.jwtEncoder, support.rsaKey,
                support.publicJwkSet, support.mockEnv, switchableManager, switchableService, support.redisRevocationSync
        );
        ReflectionTestUtils.setField(controller, "jwtIssuer", "rag-admin");
        ReflectionTestUtils.setField(controller, "jwtAudience", "rag-engine");
        ReflectionTestUtils.setField(controller, "jwtTtlMinutes", 10);

        Map<?, ?> sessionLocks = (Map<?, ?>) ReflectionTestUtils.getField(controller, "sessionRefreshLocks");
        Map<?, ?> commitLocks = (Map<?, ?>) ReflectionTestUtils.getField(controller, "userCommitLocks");
        assertNotNull(sessionLocks);
        assertNotNull(commitLocks);

        MockHttpServletRequest reqA = new MockHttpServletRequest();
        reqA.setSession(new MockHttpSession());
        MockHttpServletRequest reqB = new MockHttpServletRequest();
        reqB.setSession(new MockHttpSession());
        reqB.addHeader("X-Test-Tag", "staff");

        var pool = Executors.newFixedThreadPool(1);
        try {
            Future<Integer> fA = pool.submit(() -> {
                try {
                    controller.exchangeToken(tenantOldUser, authTokenOld, reqA, new MockHttpServletResponse());
                    return 200;
                } catch (ResponseStatusException ex) {
                    return ex.getStatusCode().value();
                }
            });
            assertTrue(inLoadUserA.await(5, TimeUnit.SECONDS));

            // 会话 B（default_tenant）以 STAFF + 已同步部门无变更成功换票
            Map<String, Object> respB = controller.exchangeToken(targetTenantStaffUser, authTokenTarget, reqB, new MockHttpServletResponse());
            String tokenB = (String) respB.get("access_token");
            assertNotNull(tokenB);
            Jwt jwtB = NimbusJwtDecoder.withPublicKey(support.rsaKey.toRSAPublicKey()).build().decode(tokenB);
            assertEquals(userId.toString(), jwtB.getSubject());
            assertEquals(0L, support.redisRevocationSync.getPermissionChangedAtMs(userId.toString()),
                    "会话 B 为无变更刷新，不得写入 perm_changed 时间戳");

            releaseA.countDown();
            assertEquals(401, fA.get(5, TimeUnit.SECONDS), "异租户会话刷新回退至 default_tenant 的跨键换票必须返回 401");
            assertNull(reqA.getSession(false), "跨租户刷新被拒绝后必须销毁本地会话 A");
            UserRecord afterConcurrent = support.identityMapper.findUserById(IdentityMapper.DEFAULT_TENANT_ID, userId).orElseThrow();
            assertEquals("STAFF", afterConcurrent.positionCode(), "目标租户 PG 职级绝不得被异租户迟到的 MANAGER 声明覆盖");
            assertEquals(0L, support.redisRevocationSync.getPermissionChangedAtMs(userId.toString()),
                    "跨租户拒绝不得误污染目标租户 perm_changed 时间戳");

            // 非并发直接跨租户刷新（tenant_old -> 显式 default_tenant）也必须返回 401 并销毁会话
            MockHttpServletRequest reqDirect = new MockHttpServletRequest();
            reqDirect.setSession(new MockHttpSession());
            reqDirect.addHeader("X-Test-Tag", "direct-default");
            ResponseStatusException directEx = assertThrows(ResponseStatusException.class,
                    () -> controller.exchangeToken(tenantOldUser, authTokenOld, reqDirect, new MockHttpServletResponse()));
            assertEquals(401, directEx.getStatusCode().value());
            assertNull(reqDirect.getSession(false), "直接跨租户刷新被拒绝后必须销毁本地会话");
            UserRecord afterDirect = support.identityMapper.findUserById(IdentityMapper.DEFAULT_TENANT_ID, userId).orElseThrow();
            assertEquals("STAFF", afterDirect.positionCode(), "目标租户 PG 职级绝不得被直接跨租户刷新覆盖");

            assertEquals(0, sessionLocks.size());
            assertEquals(0, commitLocks.size());
        } finally {
            pool.shutdownNow();
        }
    }
}
