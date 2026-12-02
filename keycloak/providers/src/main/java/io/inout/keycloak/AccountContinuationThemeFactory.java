package io.inout.keycloak;

import org.keycloak.models.KeycloakSession;
import org.keycloak.theme.DefaultThemeSelectorProvider;
import org.keycloak.theme.DefaultThemeSelectorProviderFactory;
import org.keycloak.theme.Theme;
import org.keycloak.theme.ThemeSelectorProvider;

public final class AccountContinuationThemeFactory extends DefaultThemeSelectorProviderFactory {
    private static final String CONTINUATION_CALLBACK = "/api/auth/callback/keycloak-required-actions";

    @Override
    public ThemeSelectorProvider create(KeycloakSession session) {
        return new DefaultThemeSelectorProvider(session) {
            @Override
            public String getThemeName(Theme.Type type) {
                String theme = super.getThemeName(type);
                if (type == Theme.Type.LOGIN && "inout-app-errors".equals(theme)) {
                    var auth = session.getContext().getAuthenticationSession();
                    if (auth != null && "inout-frontend".equals(auth.getClient().getClientId()) &&
                        auth.getRedirectUri() != null && auth.getRedirectUri().endsWith(CONTINUATION_CALLBACK)) {
                        return "keycloak.v2";
                    }
                }
                return theme;
            }
        };
    }

    @Override
    public String getId() {
        return "inout-account-continuation";
    }

    @Override
    public int order() {
        return 1;
    }
}
