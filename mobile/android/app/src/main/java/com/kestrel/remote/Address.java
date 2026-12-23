package com.kestrel.remote;

import java.net.URI;
import java.net.URISyntaxException;
import java.util.Locale;

/** The one Kestrel address the app talks to: https, a host, an optional port, nothing else. */
final class Address {
    private Address() {}

    /** The origin ("https://pc.example.ts.net:8444") for what was typed, or null if it is not acceptable. */
    static String origin(String typed) {
        String text = typed == null ? "" : typed.trim();
        if (text.isEmpty()) return null;
        if (!text.contains("://")) text = "https://" + text;
        try {
            URI uri = new URI(text);
            if (!"https".equalsIgnoreCase(uri.getScheme()) || uri.getHost() == null || uri.getUserInfo() != null) {
                return null;
            }
            String port = uri.getPort() == -1 || uri.getPort() == 443 ? "" : ":" + uri.getPort();
            return "https://" + uri.getHost().toLowerCase(Locale.ROOT) + port;
        } catch (URISyntaxException e) {
            return null;
        }
    }

    static boolean sameOrigin(String origin, String url) {
        return origin != null && origin.equals(origin(url));
    }
}
