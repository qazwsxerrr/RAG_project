package com.enterprise.rag.admin.config;

import org.springframework.beans.factory.ObjectProvider;
import org.springframework.context.annotation.Bean;
import org.springframework.context.annotation.Configuration;
import org.springframework.core.ParameterizedTypeReference;
import org.springframework.http.HttpMethod;
import org.springframework.http.HttpStatus;
import org.springframework.http.RequestEntity;
import org.springframework.http.client.SimpleClientHttpRequestFactory;
import org.springframework.http.converter.FormHttpMessageConverter;
import org.springframework.security.config.annotation.web.builders.HttpSecurity;
import org.springframework.security.config.annotation.web.configuration.EnableWebSecurity;
import org.springframework.security.config.annotation.web.configurers.AbstractHttpConfigurer;
import org.springframework.security.core.GrantedAuthority;
import org.springframework.security.core.authority.SimpleGrantedAuthority;
import org.springframework.security.oauth2.client.OAuth2AuthorizedClientManager;
import org.springframework.security.oauth2.client.OAuth2AuthorizedClientProvider;
import org.springframework.security.oauth2.client.OAuth2AuthorizedClientProviderBuilder;
import org.springframework.security.oauth2.client.endpoint.RestClientRefreshTokenTokenResponseClient;
import org.springframework.security.oauth2.client.http.OAuth2ErrorResponseErrorHandler;
import org.springframework.security.oauth2.client.oidc.userinfo.OidcUserService;
import org.springframework.security.oauth2.client.registration.ClientRegistrationRepository;
import org.springframework.security.oauth2.client.userinfo.OAuth2UserRequest;
import org.springframework.security.oauth2.client.userinfo.OAuth2UserRequestEntityConverter;
import org.springframework.security.oauth2.client.userinfo.OAuth2UserService;
import org.springframework.security.oauth2.client.web.DefaultOAuth2AuthorizationRequestResolver;
import org.springframework.security.oauth2.client.web.DefaultOAuth2AuthorizedClientManager;
import org.springframework.security.oauth2.client.web.OAuth2AuthorizationRequestCustomizers;
import org.springframework.security.oauth2.client.web.OAuth2AuthorizationRequestResolver;
import org.springframework.security.oauth2.client.web.OAuth2AuthorizedClientRepository;
import org.springframework.security.oauth2.core.OAuth2AccessToken;
import org.springframework.security.oauth2.core.OAuth2AuthenticationException;
import org.springframework.security.oauth2.core.OAuth2AuthorizationException;
import org.springframework.security.oauth2.core.OAuth2Error;
import org.springframework.security.oauth2.core.http.converter.OAuth2AccessTokenResponseHttpMessageConverter;
import org.springframework.security.oauth2.core.user.DefaultOAuth2User;
import org.springframework.security.oauth2.core.user.OAuth2User;
import org.springframework.security.oauth2.core.user.OAuth2UserAuthority;
import org.springframework.security.web.SecurityFilterChain;
import org.springframework.security.web.authentication.HttpStatusEntryPoint;
import org.springframework.util.StringUtils;
import org.springframework.web.client.RestClient;
import org.springframework.web.client.RestClientException;

import java.time.Duration;
import java.util.LinkedHashSet;
import java.util.Map;
import java.util.Objects;
import java.util.Set;

/**
 * 企业 OIDC 认证网关安全配置：仅负责 OIDC 登录回调、RS256 cv=1 令牌签发、JWKS 与内部模型密钥租约。
 */
@Configuration
@EnableWebSecurity
public class SecurityConfig {

    private static final ParameterizedTypeReference<Map<String, Object>> USER_INFO_RESPONSE_TYPE =
            new ParameterizedTypeReference<>() {};

    private static SimpleClientHttpRequestFactory createOidcRequestFactory() {
        SimpleClientHttpRequestFactory factory = new SimpleClientHttpRequestFactory();
        factory.setConnectTimeout(Duration.ofSeconds(5));
        factory.setReadTimeout(Duration.ofSeconds(8));
        return factory;
    }

    private static OAuth2AuthenticationException oauth2Error(String code, String msg, Throwable cause) {
        OAuth2Error err = new OAuth2Error(code, msg, null);
        return cause != null ? new OAuth2AuthenticationException(err, cause) : new OAuth2AuthenticationException(err);
    }

    @Bean
    public OAuth2AuthorizedClientManager authorizedClientManager(
            ClientRegistrationRepository repo, OAuth2AuthorizedClientRepository authRepo) {
        RestClient refreshClient = RestClient.builder()
                .requestFactory(createOidcRequestFactory())
                .configureMessageConverters(c -> {
                    c.addCustomConverter(new FormHttpMessageConverter());
                    c.addCustomConverter(new OAuth2AccessTokenResponseHttpMessageConverter());
                })
                .defaultStatusHandler(new OAuth2ErrorResponseErrorHandler()).build();
        RestClientRefreshTokenTokenResponseClient refreshTokenClient = new RestClientRefreshTokenTokenResponseClient();
        refreshTokenClient.setRestClient(refreshClient);
        OAuth2AuthorizedClientProvider provider = OAuth2AuthorizedClientProviderBuilder.builder()
                .authorizationCode()
                .refreshToken(b -> b.clockSkew(Duration.ofSeconds(60)).accessTokenResponseClient(refreshTokenClient))
                .build();
        DefaultOAuth2AuthorizedClientManager manager = new DefaultOAuth2AuthorizedClientManager(repo, authRepo);
        manager.setAuthorizedClientProvider(provider);
        return manager;
    }

    @Bean
    public OidcUserService oidcUserService() {
        RestClient userInfoRestClient = RestClient.builder()
                .requestFactory(createOidcRequestFactory())
                .defaultStatusHandler(new OAuth2ErrorResponseErrorHandler())
                .build();
        OAuth2UserRequestEntityConverter requestEntityConverter = new OAuth2UserRequestEntityConverter();

        OAuth2UserService<OAuth2UserRequest, OAuth2User> delegateUserService = userRequest -> {
            String registrationId = userRequest.getClientRegistration().getRegistrationId();
            var userInfoEndpoint = userRequest.getClientRegistration().getProviderDetails().getUserInfoEndpoint();
            if (!StringUtils.hasText(userInfoEndpoint.getUri())) {
                throw oauth2Error("missing_user_info_uri",
                        "Missing required UserInfo Uri in UserInfoEndpoint for Client Registration: " + registrationId, null);
            }
            String userNameAttributeName = userInfoEndpoint.getUserNameAttributeName();
            if (!StringUtils.hasText(userNameAttributeName)) {
                throw oauth2Error("missing_user_name_attribute",
                        "Missing required \"user name\" attribute name in UserInfoEndpoint for Client Registration: " + registrationId, null);
            }

            RequestEntity<?> requestEntity = requestEntityConverter.convert(userRequest);
            Map<String, Object> userAttributes;
            try {
                RestClient.RequestBodySpec reqSpec = userInfoRestClient
                        .method(Objects.requireNonNullElse(requestEntity.getMethod(), HttpMethod.GET))
                        .uri(requestEntity.getUrl())
                        .headers(headers -> headers.addAll(requestEntity.getHeaders()));
                if (requestEntity.getBody() != null) {
                    reqSpec.body(requestEntity.getBody());
                }
                userAttributes = reqSpec.retrieve().body(USER_INFO_RESPONSE_TYPE);
            } catch (OAuth2AuthorizationException ex) {
                throw oauth2Error("invalid_user_info_response",
                        "An error occurred while attempting to retrieve the UserInfo Resource: " + ex.getError(), ex);
            } catch (RestClientException ex) {
                throw oauth2Error("invalid_user_info_response",
                        "An error occurred while attempting to retrieve the UserInfo Resource: " + ex.getMessage(), ex);
            }
            if (userAttributes == null) {
                throw oauth2Error("invalid_user_info_response",
                        "An error occurred while attempting to retrieve the UserInfo Resource: empty response body", null);
            }

            Set<GrantedAuthority> authorities = new LinkedHashSet<>();
            authorities.add(new OAuth2UserAuthority(userAttributes));
            for (String scope : userRequest.getAccessToken().getScopes()) {
                authorities.add(new SimpleGrantedAuthority("SCOPE_" + scope));
            }
            return new DefaultOAuth2User(authorities, userAttributes, userNameAttributeName);
        };

        OidcUserService service = new OidcUserService();
        service.setOauth2UserService(delegateUserService);
        // 换票刷新时强制从标准 OIDC UserInfo 端点拉取最新多部门与角色组声明
        service.setRetrieveUserInfo(req -> StringUtils.hasText(
                req.getClientRegistration().getProviderDetails().getUserInfoEndpoint().getUri()));
        return service;
    }

    @Bean
    public SecurityFilterChain securityFilterChain(
            HttpSecurity http, ObjectProvider<ClientRegistrationRepository> repoProvider) throws Exception {
        ClientRegistrationRepository repo = repoProvider.getIfAvailable();
        http.formLogin(AbstractHttpConfigurer::disable)
                .httpBasic(AbstractHttpConfigurer::disable)
                .csrf(csrf -> csrf.ignoringRequestMatchers(
                        "/api/admin/auth/token", "/api/admin/internal/**", "/api/admin/auth/logout"))
                .oauth2Login(oauth2 -> {
                    if (repo != null) {
                        oauth2.authorizationEndpoint(ep -> ep.authorizationRequestResolver(pkceAuthorizationRequestResolver(repo)));
                    }
                    oauth2.defaultSuccessUrl("/auth/callback", true);
                })
                // 由 AuthController#logout 接管登出，提取 id_token 构造 OIDC RP-Initiated Logout 地址后再销毁本地 Session
                .logout(AbstractHttpConfigurer::disable)
                .exceptionHandling(ex -> ex.defaultAuthenticationEntryPointFor(
                        new HttpStatusEntryPoint(HttpStatus.UNAUTHORIZED), req -> req.getServletPath().startsWith("/api/")))
                .authorizeHttpRequests(auth -> auth
                        .requestMatchers("/.well-known/jwks.json", "/oauth2/**", "/login/oauth2/**",
                                "/api/admin/internal/**", "/api/admin/auth/logout").permitAll()
                        .requestMatchers("/api/admin/auth/token").authenticated()
                        .anyRequest().denyAll());
        return http.build();
    }

    private OAuth2AuthorizationRequestResolver pkceAuthorizationRequestResolver(ClientRegistrationRepository repo) {
        DefaultOAuth2AuthorizationRequestResolver resolver =
                new DefaultOAuth2AuthorizationRequestResolver(repo, "/oauth2/authorization");
        resolver.setAuthorizationRequestCustomizer(OAuth2AuthorizationRequestCustomizers.withPkce());
        return resolver;
    }
}
