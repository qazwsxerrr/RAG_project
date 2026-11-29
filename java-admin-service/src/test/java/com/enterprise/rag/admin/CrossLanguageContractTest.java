package com.enterprise.rag.admin;

import com.enterprise.rag.admin.config.JwtConfig;
import com.nimbusds.jose.jwk.JWKSet;
import com.nimbusds.jose.jwk.RSAKey;
import org.junit.jupiter.api.Test;
import org.springframework.security.oauth2.jwt.JwsHeader;
import org.springframework.security.oauth2.jwt.Jwt;
import org.springframework.security.oauth2.jwt.JwtClaimsSet;
import org.springframework.security.oauth2.jwt.JwtEncoder;
import org.springframework.security.oauth2.jwt.JwtEncoderParameters;
import org.springframework.security.oauth2.jwt.NimbusJwtDecoder;
import org.springframework.test.util.ReflectionTestUtils;

import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.nio.file.Paths;
import java.security.KeyPair;
import java.security.KeyPairGenerator;
import java.security.interfaces.RSAPublicKey;
import java.time.Instant;
import java.util.*;

import static org.junit.jupiter.api.Assertions.*;

/** Java 极简身份 JWT (cv=1) 与 JWKS 公钥轮换跨语言契约测试。 */
class CrossLanguageContractTest {
    @Test
    void jwksPublishesCurrentAndPreviousPublicKeys() throws Exception {
        KeyPairGenerator kpg = KeyPairGenerator.getInstance("RSA");
        kpg.initialize(2048);
        KeyPair prevPair = kpg.generateKeyPair();
        String pem = "-----BEGIN PUBLIC KEY-----\n"
                + Base64.getMimeEncoder(64, "\n".getBytes(StandardCharsets.UTF_8))
                .encodeToString(prevPair.getPublic().getEncoded())
                + "\n-----END PUBLIC KEY-----\n";
        Path tempPub = Files.createTempFile("prev_rsa_pub_", ".pem");
        try {
            Files.writeString(tempPub, pem, StandardCharsets.UTF_8);
            JwtConfig rotCfg = new JwtConfig();
            Path privPath = Paths.get("../keys/rsa_private.pem").toAbsolutePath().normalize();
            Path pubPath = Paths.get("../keys/rsa_public.pem").toAbsolutePath().normalize();
            ReflectionTestUtils.setField(rotCfg, "keyId", "rag-admin-key-2");
            ReflectionTestUtils.setField(rotCfg, "privateKeyPath", privPath.toString());
            ReflectionTestUtils.setField(rotCfg, "publicKeyPath", pubPath.toString());
            ReflectionTestUtils.setField(rotCfg, "previousKeyId", "rag-admin-key-1");
            ReflectionTestUtils.setField(rotCfg, "previousPublicKeyPath", tempPub.toString());

            RSAKey activeKey = rotCfg.rsaKey();
            JWKSet jwkSet = rotCfg.publicJwkSet(activeKey);
            assertEquals(2, jwkSet.getKeys().size());
            assertNotNull(jwkSet.getKeyByKeyId("rag-admin-key-2"));
            assertNotNull(jwkSet.getKeyByKeyId("rag-admin-key-1"));
            assertTrue(((RSAKey) jwkSet.getKeyByKeyId("rag-admin-key-1")).toRSAPublicKey() instanceof RSAPublicKey);
        } finally {
            Files.deleteIfExists(tempPub);
        }
    }

    @Test
    void signedMinimalIdentityTokenPreservesConsumerClaims() throws Exception {
        JwtConfig config = AuthTestSupport.jwtConfig();
        RSAKey key = config.rsaKey();
        JwtEncoder encoder = config.jwtEncoder(config.jwkSource(key));
        Instant now = Instant.now().truncatedTo(java.time.temporal.ChronoUnit.SECONDS);

        JwtClaimsSet claims = JwtClaimsSet.builder()
                .issuer("rag-admin")
                .audience(List.of("rag-engine"))
                .subject(UUID.randomUUID().toString())
                .claim("username", "极简身份契约测试员工")
                .claim("tenant_id", "default_tenant")
                .claim("authz_ver", 7L)
                .claim("policy_epoch", 12L)
                .claim("is_to_c", false)
                .claim("cv", 1)
                .claim("typ", "access")
                .claim("iat_ms", now.toEpochMilli())
                .issuedAt(now)
                .expiresAt(now.plusSeconds(600))
                .build();

        JwsHeader header = JwsHeader.with(() -> "RS256").keyId(key.getKeyID()).type("JWT").build();
        String token = encoder.encode(JwtEncoderParameters.from(header, claims)).getTokenValue();
        Jwt decoded = NimbusJwtDecoder.withPublicKey(key.toRSAPublicKey()).build().decode(token);

        assertEquals(key.getKeyID(), decoded.getHeaders().get("kid"));
        assertEquals(claims.getClaims().keySet(), decoded.getClaims().keySet());
        assertEquals(1, ((Number) decoded.getClaim("cv")).intValue());
        assertNull(decoded.getClaim("role_assignments"));
        assertNull(decoded.getClaim("roles"));
        assertNull(decoded.getClaim("perms"));
    }

    @Test
    void generateCrossLanguageFixtureForPython() throws Exception {
        JwtConfig config = AuthTestSupport.jwtConfig();
        RSAKey key = config.rsaKey();
        JwtEncoder encoder = config.jwtEncoder(config.jwkSource(key));
        JwsHeader header = JwsHeader.with(() -> "RS256").keyId(key.getKeyID()).type("JWT").build();
        Instant now = Instant.now().truncatedTo(java.time.temporal.ChronoUnit.SECONDS);

        Map<String, String> fixture = new LinkedHashMap<>();
        fixture.put("developer_token", encodeMinimalToken(
                encoder, header, now, 600,
                UUID.nameUUIDFromBytes("java-fixture-dev".getBytes(StandardCharsets.UTF_8)).toString(),
                "张工", "default_tenant", false));
        fixture.put("accountant_token", encodeMinimalToken(
                encoder, header, now, 600,
                UUID.nameUUIDFromBytes("java-fixture-acc".getBytes(StandardCharsets.UTF_8)).toString(),
                "王会计", "default_tenant", false));
        fixture.put("admin_token", encodeMinimalToken(
                encoder, header, now, 600,
                UUID.nameUUIDFromBytes("java-fixture-adm".getBytes(StandardCharsets.UTF_8)).toString(),
                "系统管理员", "default_tenant", false));
        fixture.put("to_c_token", encodeMinimalToken(
                encoder, header, now, 600,
                UUID.nameUUIDFromBytes("java-fixture-toc".getBytes(StandardCharsets.UTF_8)).toString(),
                "外部ToC用户", "default_tenant", true));
        fixture.put("expired_token", encodeMinimalToken(
                encoder, header, now.minusSeconds(1200), 600,
                UUID.nameUUIDFromBytes("java-fixture-exp".getBytes(StandardCharsets.UTF_8)).toString(),
                "过期测试员工", "default_tenant", false));

        Path outPath = Paths.get("../backend/tests/fixtures/java_issued_tokens.json").toAbsolutePath().normalize();
        Files.createDirectories(outPath.getParent());
        tools.jackson.databind.ObjectMapper om = new tools.jackson.databind.ObjectMapper();
        Files.writeString(outPath, om.writerWithDefaultPrettyPrinter().writeValueAsString(fixture), StandardCharsets.UTF_8);
        assertTrue(Files.isRegularFile(outPath));
    }

    private static String encodeMinimalToken(
            JwtEncoder encoder, JwsHeader header, Instant issuedAt, long ttlSec,
            String sub, String username, String tenantId, boolean isToC
    ) {
        JwtClaimsSet claims = JwtClaimsSet.builder()
                .issuer("rag-admin")
                .audience(List.of("rag-engine"))
                .subject(sub)
                .claim("username", username)
                .claim("tenant_id", tenantId)
                .claim("authz_ver", 1L)
                .claim("policy_epoch", 1L)
                .claim("is_to_c", isToC)
                .claim("cv", 1)
                .claim("typ", "access")
                .claim("iat_ms", issuedAt.toEpochMilli())
                .issuedAt(issuedAt)
                .expiresAt(issuedAt.plusSeconds(ttlSec))
                .build();
        return encoder.encode(JwtEncoderParameters.from(header, claims)).getTokenValue();
    }
}
