package com.enterprise.rag.admin;

import com.enterprise.rag.admin.config.JwtConfig;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.jdbc.datasource.DriverManagerDataSource;
import org.springframework.security.core.authority.SimpleGrantedAuthority;
import org.springframework.security.oauth2.core.oidc.OidcIdToken;
import org.springframework.security.oauth2.core.oidc.user.DefaultOidcUser;
import org.springframework.security.oauth2.core.oidc.user.OidcUser;
import org.springframework.test.util.ReflectionTestUtils;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.nio.file.Paths;
import java.security.KeyPair;
import java.security.KeyPairGenerator;
import java.time.Instant;
import java.util.*;

/** 测试配置与纯构造工具，各测试组显式选择所需组件。 */
final class AuthTestSupport {
    private static volatile Path[] ephemeralRsaKeyPaths;

    private AuthTestSupport() {}

    static JdbcTemplate database() throws Exception {
        Map<String, String> dotEnv = loadWorkspaceDotEnv();
        String pgHost = dotEnv.getOrDefault("POSTGRES_HOST", "127.0.0.1");
        String pgPort = dotEnv.getOrDefault("POSTGRES_PORT", "5432");
        String pgDb = dotEnv.getOrDefault("POSTGRES_DB", "rag_enterprise");
        String pgUser = dotEnv.getOrDefault("SPRING_DATASOURCE_USERNAME", dotEnv.getOrDefault("POSTGRES_USER", "postgres"));
        String pgPass = dotEnv.getOrDefault("SPRING_DATASOURCE_PASSWORD", dotEnv.getOrDefault("POSTGRES_PASSWORD", "postgres_password"));
        String jdbcUrl = dotEnv.getOrDefault(
                "SPRING_DATASOURCE_URL",
                "jdbc:postgresql://" + pgHost + ":" + pgPort + "/" + pgDb
        );
        DriverManagerDataSource dataSource = new DriverManagerDataSource(jdbcUrl, pgUser, pgPass);
        dataSource.setDriverClassName("org.postgresql.Driver");
        return new JdbcTemplate(dataSource);
    }

    static Path[] resolveTestRsaKeyPaths() throws Exception {
        Map<String, String> dotEnv = loadWorkspaceDotEnv();
        String envPriv = dotEnv.get("JWT_PRIVATE_KEY_PATH");
        String envPub = dotEnv.get("JWT_PUBLIC_KEY_PATH");
        if (envPriv != null && !envPriv.isBlank() && envPub != null && !envPub.isBlank()) {
            Path pPriv = Paths.get(envPriv.trim()).toAbsolutePath().normalize();
            Path pPub = Paths.get(envPub.trim()).toAbsolutePath().normalize();
            if (Files.isRegularFile(pPriv) && Files.isRegularFile(pPub)) {
                return new Path[]{pPriv, pPub};
            }
        }
        Path privPath = Paths.get("../keys/rsa_private.pem").toAbsolutePath().normalize();
        Path pubPath = Paths.get("../keys/rsa_public.pem").toAbsolutePath().normalize();
        if (Files.isRegularFile(privPath) && Files.isRegularFile(pubPath)) {
            return new Path[]{privPath, pubPath};
        }
        Path[] cached = ephemeralRsaKeyPaths;
        if (cached != null && Files.isRegularFile(cached[0]) && Files.isRegularFile(cached[1])) {
            return cached;
        }
        synchronized (AuthTestSupport.class) {
            if (ephemeralRsaKeyPaths == null
                    || !Files.isRegularFile(ephemeralRsaKeyPaths[0])
                    || !Files.isRegularFile(ephemeralRsaKeyPaths[1])) {
                KeyPairGenerator kpg = KeyPairGenerator.getInstance("RSA");
                kpg.initialize(2048);
                KeyPair kp = kpg.generateKeyPair();
                Base64.Encoder mime = Base64.getMimeEncoder(64, "\n".getBytes(StandardCharsets.UTF_8));
                String privPem = "-----BEGIN PRIVATE KEY-----\n"
                        + mime.encodeToString(kp.getPrivate().getEncoded())
                        + "\n-----END PRIVATE KEY-----\n";
                String pubPem = "-----BEGIN PUBLIC KEY-----\n"
                        + mime.encodeToString(kp.getPublic().getEncoded())
                        + "\n-----END PUBLIC KEY-----\n";
                Path tmpPriv = Files.createTempFile("rag_test_rsa_priv_", ".pem");
                Path tmpPub = Files.createTempFile("rag_test_rsa_pub_", ".pem");
                Files.writeString(tmpPriv, privPem, StandardCharsets.UTF_8);
                Files.writeString(tmpPub, pubPem, StandardCharsets.UTF_8);
                tmpPriv.toFile().deleteOnExit();
                tmpPub.toFile().deleteOnExit();
                ephemeralRsaKeyPaths = new Path[]{tmpPriv, tmpPub};
            }
            return ephemeralRsaKeyPaths;
        }
    }

    static JwtConfig jwtConfig() throws Exception {
        JwtConfig jwtConfig = new JwtConfig();
        Path[] keyPaths = resolveTestRsaKeyPaths();
        ReflectionTestUtils.setField(jwtConfig, "keyId", "rag-admin-key-1");
        ReflectionTestUtils.setField(jwtConfig, "privateKeyPath", keyPaths[0].toString());
        ReflectionTestUtils.setField(jwtConfig, "publicKeyPath", keyPaths[1].toString());
        ReflectionTestUtils.setField(jwtConfig, "previousKeyId", "");
        ReflectionTestUtils.setField(jwtConfig, "previousPublicKeyPath", "");

        return jwtConfig;
    }

    static Map<String, String> loadWorkspaceDotEnv() throws Exception {
        Map<String, String> map = new HashMap<>();
        Path envFile = Paths.get("../.env").toAbsolutePath().normalize();
        if (Files.isRegularFile(envFile)) {
            for (String rawLine : Files.readAllLines(envFile, StandardCharsets.UTF_8)) {
                String line = rawLine.trim();
                if (line.isEmpty() || line.startsWith("#") || !line.contains("=")) {
                    continue;
                }
                int idx = line.indexOf('=');
                String k = line.substring(0, idx).trim();
                String v = line.substring(idx + 1).trim();
                if ((v.startsWith("\"") && v.endsWith("\"")) || (v.startsWith("'") && v.endsWith("'"))) {
                    v = v.substring(1, v.length() - 1);
                }
                map.put(k, v);
            }
        }
        map.putAll(System.getenv());
        return map;
    }

    static OidcUser buildOidcUser(
            String sub,
            String username,
            String deptPath,
            List<String> groups,
            List<String> roles,
            String positionCode
    ) {
        Map<String, Object> claims = new HashMap<>();
        claims.put("sub", sub);
        claims.put("preferred_username", username);
        if (deptPath != null) {
            claims.put("dept_path", deptPath);
        }
        if (groups != null) {
            claims.put("groups", groups);
        }
        if (roles != null) {
            claims.put("roles", roles);
        }
        if (positionCode != null) {
            claims.put("position_code", positionCode);
        }
        OidcIdToken idToken = new OidcIdToken("mapping-test-input", Instant.now(), Instant.now().plusSeconds(3600), claims);
        return new DefaultOidcUser(List.of(new SimpleGrantedAuthority("ROLE_USER")), idToken, "preferred_username");
    }
}
