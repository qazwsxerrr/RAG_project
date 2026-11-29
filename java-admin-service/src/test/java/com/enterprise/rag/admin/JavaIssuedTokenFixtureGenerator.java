package com.enterprise.rag.admin;

import com.enterprise.rag.admin.identity.RedisRevocationSync;
import com.enterprise.rag.admin.mapper.IdentityMapper;
import org.junit.jupiter.api.Test;
import org.springframework.security.oauth2.jwt.JwsHeader;
import org.springframework.security.oauth2.jwt.JwtClaimsSet;
import org.springframework.security.oauth2.jwt.JwtEncoderParameters;
import org.springframework.test.util.ReflectionTestUtils;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.nio.file.Paths;
import java.nio.file.StandardCopyOption;
import java.time.Instant;
import java.time.temporal.ChronoUnit;
import java.util.*;

import static org.junit.jupiter.api.Assertions.*;

/** 显式执行 mvn -Dtest=JavaIssuedTokenFixtureGenerator test 生成真实 Keycloak 极简身份 JWT Fixture。 */
class JavaIssuedTokenFixtureGenerator {
    @Test
    void generateFixtures() throws Exception {
        try (OidcTestSupport support = new OidcTestSupport()) {
            ReflectionTestUtils.setField(support.authController, "jwtTtlMinutes", 30);
            List<OidcTestSupport.UserStateSnapshot> snapshots = new ArrayList<>();
            String json;
            try {
                String developerToken = issueForKeycloakUser(support, snapshots, "developer");
                String accountantToken = issueForKeycloakUser(support, snapshots, "accountant");
                String adminToken = issueForKeycloakUser(support, snapshots, "admin");

                JwsHeader header = JwsHeader.with(() -> "RS256").keyId(support.rsaKey.getKeyID()).type("JWT").build();
                Instant now = Instant.now();
                String toCToken = support.jwtEncoder.encode(JwtEncoderParameters.from(header, JwtClaimsSet.builder()
                        .issuer("rag-admin").audience(List.of("rag-engine")).subject("c_user_999")
                        .claim("username", "外部C端访客").claim("tenant_id", "default_tenant")
                        .claim("authz_ver", 1L).claim("policy_epoch", 1L)
                        .claim("is_to_c", true).claim("cv", 1).claim("typ", "access")
                        .claim("iat_ms", now.toEpochMilli()).issuedAt(now).expiresAt(now.plus(30, ChronoUnit.MINUTES))
                        .build())).getTokenValue();

                String expiredToken = support.jwtEncoder.encode(JwtEncoderParameters.from(header, JwtClaimsSet.builder()
                        .issuer("rag-admin").audience(List.of("rag-engine")).subject("user_expired_01")
                        .claim("username", "过期员工").claim("tenant_id", "default_tenant")
                        .claim("authz_ver", 1L).claim("policy_epoch", 1L)
                        .claim("is_to_c", false).claim("cv", 1).claim("typ", "access")
                        .claim("iat_ms", now.minus(120, ChronoUnit.MINUTES).toEpochMilli())
                        .issuedAt(now.minus(120, ChronoUnit.MINUTES)).expiresAt(now.minus(60, ChronoUnit.MINUTES))
                        .build())).getTokenValue();

                json = "{\n" +
                        "  \"issuer\": \"rag-admin\",\n" +
                        "  \"audience\": \"rag-engine\",\n" +
                        "  \"kid\": \"" + support.rsaKey.getKeyID() + "\",\n" +
                        "  \"developer_token\": \"" + developerToken + "\",\n" +
                        "  \"accountant_token\": \"" + accountantToken + "\",\n" +
                        "  \"admin_token\": \"" + adminToken + "\",\n" +
                        "  \"to_c_token\": \"" + toCToken + "\",\n" +
                        "  \"expired_token\": \"" + expiredToken + "\"\n" +
                        "}\n";
            } finally {
                for (int i = snapshots.size() - 1; i >= 0; i--) {
                    support.restoreUserState(snapshots.get(i));
                }
                ReflectionTestUtils.setField(support.authController, "jwtTtlMinutes", 10);
            }
            Path fixtureDir = Paths.get("../backend/tests/fixtures").toAbsolutePath().normalize();
            Files.createDirectories(fixtureDir);
            Path fixtureFile = fixtureDir.resolve("java_issued_tokens.json");
            Path temporaryFile = Files.createTempFile(fixtureDir, "java_issued_tokens-", ".json");
            try {
                Files.writeString(temporaryFile, json, StandardCharsets.UTF_8);
                Files.move(temporaryFile, fixtureFile, StandardCopyOption.ATOMIC_MOVE, StandardCopyOption.REPLACE_EXISTING);
                assertTrue(Files.exists(fixtureFile));
            } finally {
                Files.deleteIfExists(temporaryFile);
            }
        }
    }

    private static String issueForKeycloakUser(
            OidcTestSupport support, List<OidcTestSupport.UserStateSnapshot> snapshots, String username
    ) throws Exception {
        OidcTestSupport.RealKeycloakSession session = support.loginViaRealKeycloakPkce(username, "Rag@123456");
        String sub = session.oidcUser().getSubject();
        snapshots.add(support.snapshotUserState(sub));
        support.identityMapper.findUser(IdentityMapper.DEFAULT_TENANT_ID, "oidc:corp-sso", sub).ifPresent(u -> {
            if (!u.isActive()) {
                support.jdbcTemplate.update("UPDATE sys_users SET is_active = TRUE WHERE id = ?", u.id());
            }
            support.redisRevocationSync.clearUserRevoked(u.id().toString());
            support.stringRedisTemplate.delete(RedisRevocationSync.PERM_CHANGED_KEY_PREFIX + u.id());
        });
        return (String) support.authController.exchangeToken(
                session.oidcUser(), session.authToken(), session.request(), session.response()
        ).get("access_token");
    }
}
