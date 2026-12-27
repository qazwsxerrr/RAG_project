package com.enterprise.rag.admin;

import com.enterprise.rag.admin.identity.RedisRevocationSync;
import com.enterprise.rag.admin.identity.UserMappingService;
import com.enterprise.rag.admin.identity.UserMappingService.MappedIdentity;
import com.enterprise.rag.admin.mapper.IdentityMapper;
import org.junit.jupiter.api.AfterEach;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.ValueSource;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.security.oauth2.core.oidc.OidcUserInfo;
import org.springframework.security.oauth2.core.oidc.user.DefaultOidcUser;
import org.springframework.security.oauth2.core.oidc.user.OidcUser;
import org.springframework.web.server.ResponseStatusException;

import java.util.*;

import static org.junit.jupiter.api.Assertions.*;

/** Java IdP 身份建档、部门同步、职级校验与停用拦截测试。 */
class DatabaseProvisioningTest {
    private JdbcTemplate jdbcTemplate;
    private IdentityMapper identityMapper;
    private UserMappingService userMappingService;
    private RedisRevocationSync redisRevocationSync;
    private RedisTestSupport redis;
    private final List<String> createdExternalIds = new ArrayList<>();
    private final List<String> touchedRedisUserIds = new ArrayList<>();

    @BeforeEach
    void setUp() throws Exception {
        jdbcTemplate = AuthTestSupport.database();
        identityMapper = new IdentityMapper(jdbcTemplate);
        redis = new RedisTestSupport();
        redisRevocationSync = redis.revocations;
        userMappingService = new UserMappingService(identityMapper, redisRevocationSync);
    }

    @AfterEach
    void tearDown() {
        if (redis == null) return;
        try {
            for (String extId : createdExternalIds) {
                identityMapper.findUser(IdentityMapper.DEFAULT_TENANT_ID, "oidc:corp-sso", extId)
                        .ifPresent(u -> redis.userIds.add(u.id().toString()));
                jdbcTemplate.update("DELETE FROM sys_users WHERE id_source = 'oidc:corp-sso' AND external_id = ?", extId);
            }
        } finally {
            redis.userIds.addAll(touchedRedisUserIds);
            redis.close();
        }
    }

    private UUID preCreateUser(String extId, String name, String positionCode, String deptPath) {
        UUID userId = UUID.randomUUID();
        jdbcTemplate.update(
                "INSERT INTO sys_users (id, tenant_id, external_id, id_source, real_name, is_active, position_code, authz_version, created_at) " +
                "VALUES (?, 'default_tenant', ?, 'oidc:corp-sso', ?, TRUE, ?, 1, NOW())",
                userId, extId, name, positionCode
        );
        IdentityMapper.DepartmentRecord dept = identityMapper.ensureDepartmentPath(IdentityMapper.DEFAULT_TENANT_ID, deptPath);
        jdbcTemplate.update(
                "INSERT INTO sys_user_departments (id, tenant_id, user_id, department_id, dept_path, is_primary, created_at) " +
                "VALUES (?, 'default_tenant', ?, ?, ?, TRUE, NOW())",
                UUID.randomUUID(), userId, dept.id(), dept.path()
        );
        touchedRedisUserIds.add(userId.toString());
        return userId;
    }

    @Test
    void newUserSyncedFromIdpWithDepartmentsAndPosition() {
        String extId = "emp-dev-local-" + UUID.randomUUID();
        createdExternalIds.add(extId);
        OidcUser oidcUser = AuthTestSupport.buildOidcUser(
                extId, "张研发", null,
                List.of("/corp/总公司/研发中心/技术部"),
                null, "STAFF"
        );
        MappedIdentity mapped = userMappingService.mapAndProvision(oidcUser);
        touchedRedisUserIds.add(mapped.user().id().toString());
        assertEquals("STAFF", mapped.user().positionCode());
        assertTrue(mapped.idpDepartmentsMutated());
        List<IdentityMapper.UserDepartmentRecord> depts = identityMapper.listPersistedUserDepartments(
                IdentityMapper.DEFAULT_TENANT_ID, mapped.user().id());
        assertEquals(1, depts.size());
        assertEquals("/总公司/研发中心/技术部", depts.getFirst().deptPath());
    }

    @Test
    void missingDeptPathOrNonCorpGroupRejected403() {
        String extId = "emp-nodept-" + UUID.randomUUID();
        createdExternalIds.add(extId);
        OidcUser oidcUser = AuthTestSupport.buildOidcUser(
                extId, "无部门员工", null, List.of("/vpn-users"), null, "STAFF"
        );
        ResponseStatusException ex = assertThrows(ResponseStatusException.class,
                () -> userMappingService.mapAndProvision(oidcUser));
        assertEquals(403, ex.getStatusCode().value());
        assertTrue(identityMapper.findUser(IdentityMapper.DEFAULT_TENANT_ID, "oidc:corp-sso", extId).isEmpty());
    }

    @Test
    void missingPositionCodeRejected403AndRevokesExistingUser() {
        String extId = "emp-nopos-" + UUID.randomUUID();
        createdExternalIds.add(extId);
        OidcUser noPosUser = AuthTestSupport.buildOidcUser(
                extId, "无职级员工", "/总公司/研发中心/技术部", null, null, null
        );
        assertEquals(403, assertThrows(ResponseStatusException.class,
                () -> userMappingService.mapAndProvision(noPosUser)).getStatusCode().value());

        UUID uid = preCreateUser(extId, "转岗缺职级员工", "STAFF", "/总公司/研发中心/技术部");
        assertEquals(403, assertThrows(ResponseStatusException.class,
                () -> userMappingService.mapAndProvision(noPosUser)).getStatusCode().value());
        assertTrue(redisRevocationSync.isUserRevoked(uid.toString()));
    }

    @Test
    void disabledUserRejected403AndSyncedToRedis() {
        String extId = "emp-disabled-" + UUID.randomUUID();
        createdExternalIds.add(extId);
        UUID userId = preCreateUser(extId, "已离职员工", "STAFF", "/总公司/研发中心/技术部");
        OidcUser oidcUser = AuthTestSupport.buildOidcUser(
                extId, "已离职员工", "/总公司/研发中心/技术部", null, null, "STAFF"
        );
        jdbcTemplate.update("UPDATE sys_users SET is_active = FALSE WHERE id = ?", userId);
        assertEquals(403, assertThrows(ResponseStatusException.class,
                () -> userMappingService.mapAndProvision(oidcUser)).getStatusCode().value());
        assertTrue(redisRevocationSync.isUserRevoked(userId.toString()));
    }

    @ParameterizedTest
    @ValueSource(strings = {"missing", "empty", "null"})
    void latestUserInfoWithoutDepartmentRevokesExistingUser(String departmentState) {
        String extId = "emp-dept-removed-" + UUID.randomUUID();
        createdExternalIds.add(extId);
        UUID uid = preCreateUser(extId, "部门变更员工", "STAFF", "/总公司/研发中心/技术部");
        OidcUser original = AuthTestSupport.buildOidcUser(
                extId, "部门变更员工", "/总公司/研发中心/技术部",
                List.of("/corp/总公司/研发中心/技术部"), null, "STAFF"
        );
        Map<String, Object> latestClaims = new HashMap<>();
        latestClaims.put("sub", extId);
        latestClaims.put("position_code", "STAFF");
        if (departmentState.equals("empty")) latestClaims.put("dept_path", "");
        else if (departmentState.equals("null")) latestClaims.put("dept_path", null);
        OidcUser refreshed = withUserInfo(original, latestClaims);
        assertEquals(403, assertThrows(ResponseStatusException.class,
                () -> userMappingService.mapAndProvision(refreshed)).getStatusCode().value());
        assertTrue(redisRevocationSync.isUserRevoked(uid.toString()));
    }

    @Test
    void departmentTransferSyncsUserDepartmentsAndBumpsAuthzVersion() {
        String extId = "emp-transfer-" + UUID.randomUUID();
        createdExternalIds.add(extId);
        UUID userId = preCreateUser(extId, "调岗员工", "STAFF", "/总公司/研发中心/技术部");

        OidcUser finLogin = AuthTestSupport.buildOidcUser(
                extId, "调岗员工", "/总公司/职能中心/财务部", null, null, "STAFF"
        );
        MappedIdentity second = userMappingService.mapAndProvision(finLogin);
        assertTrue(second.idpDepartmentsMutated());
        assertTrue(second.user().authzVersion() > 1);
        List<IdentityMapper.UserDepartmentRecord> depts = identityMapper.listPersistedUserDepartments(
                IdentityMapper.DEFAULT_TENANT_ID, userId);
        assertEquals(1, depts.size());
        assertEquals("/总公司/职能中心/财务部", depts.getFirst().deptPath());
    }

    @Test
    void unknownPositionCodeRejected403() {
        String extId = "emp-unknown-pos-" + UUID.randomUUID();
        createdExternalIds.add(extId);
        preCreateUser(extId, "高管调岗测试", "EXECUTIVE", "/总公司/总裁办");
        OidcUser unmappedPosUser = AuthTestSupport.buildOidcUser(
                extId, "高管调岗测试", "/总公司/总裁办", null, null, "NEW_VP_UNMAPPED_999"
        );
        assertEquals(403, assertThrows(ResponseStatusException.class,
                () -> userMappingService.mapAndProvision(unmappedPosUser)).getStatusCode().value());
    }

    @Test
    void concurrentFirstLoginSucceedsWithoutPostgresTransactionAbort() throws Exception {
        String extId = "emp-concurrent-login-" + UUID.randomUUID();
        createdExternalIds.add(extId);
        UUID uid = preCreateUser(extId, "并发首登员工", "STAFF", "/总公司/研发中心/技术部");
        int threads = 8;
        var pool = java.util.concurrent.Executors.newFixedThreadPool(threads);
        var ready = new java.util.concurrent.CountDownLatch(threads);
        var start = new java.util.concurrent.CountDownLatch(1);
        List<java.util.concurrent.Future<MappedIdentity>> futures = new ArrayList<>();
        try {
            for (int i = 0; i < threads; i++) {
                futures.add(pool.submit(() -> {
                    OidcUser oidcUser = AuthTestSupport.buildOidcUser(
                            extId, "并发首登员工", "/总公司/研发中心/技术部", null, null, "STAFF");
                    ready.countDown();
                    start.await();
                    return userMappingService.mapAndProvision(oidcUser);
                }));
            }
            ready.await();
            start.countDown();
            Set<UUID> seenUserIds = new HashSet<>();
            for (var f : futures) {
                seenUserIds.add(f.get().user().id());
            }
            assertEquals(Set.of(uid), seenUserIds);
        } finally {
            pool.shutdownNow();
        }
    }

    @Test
    void userInfoClaimsStrictlyOverrideStaleIdTokenWithoutBackfill() {
        String extId = "emp-userinfo-override-" + UUID.randomUUID();
        createdExternalIds.add(extId);
        UUID uid = preCreateUser(extId, "旧姓名", "MANAGER", "/总公司/研发中心/技术部");
        OidcUser staleIdTokenUser = AuthTestSupport.buildOidcUser(
                extId, "旧姓名", "/总公司/研发中心/技术部", null, null, "MANAGER"
        );

        Map<String, Object> updatedClaims = new HashMap<>();
        updatedClaims.put("sub", extId);
        updatedClaims.put("preferred_username", "新姓名");
        updatedClaims.put("dept_path", "/总公司/职能中心/财务部");
        updatedClaims.put("position_code", "STAFF");
        MappedIdentity mapped = userMappingService.mapAndProvision(withUserInfo(staleIdTokenUser, updatedClaims));
        assertEquals("新姓名", mapped.user().realName());
        assertEquals("STAFF", mapped.user().positionCode());
        assertEquals(List.of("/总公司/职能中心/财务部"), identityMapper
                .listPersistedUserDepartments(IdentityMapper.DEFAULT_TENANT_ID, uid)
                .stream().map(IdentityMapper.UserDepartmentRecord::deptPath).toList());

        Map<String, Object> missingPosClaims = new HashMap<>();
        missingPosClaims.put("sub", extId);
        missingPosClaims.put("dept_path", "/总公司/职能中心/财务部");
        assertEquals(403, assertThrows(ResponseStatusException.class,
                () -> userMappingService.mapAndProvision(withUserInfo(staleIdTokenUser, missingPosClaims)))
                .getStatusCode().value());
        assertTrue(redisRevocationSync.isUserRevoked(uid.toString()));
    }

    private static OidcUser withUserInfo(OidcUser original, Map<String, Object> latestClaims) {
        return new DefaultOidcUser(original.getAuthorities(), original.getIdToken(),
                new OidcUserInfo(latestClaims), "preferred_username");
    }
}
