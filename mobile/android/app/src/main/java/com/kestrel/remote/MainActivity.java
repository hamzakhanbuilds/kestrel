package com.kestrel.remote;

import android.app.Activity;
import android.graphics.drawable.GradientDrawable;
import android.net.http.SslError;
import android.os.Bundle;
import android.os.Handler;
import android.os.Looper;
import android.text.InputType;
import android.view.Gravity;
import android.view.View;
import android.view.ViewGroup;
import android.webkit.SslErrorHandler;
import android.webkit.WebResourceError;
import android.webkit.WebResourceRequest;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import android.widget.Button;
import android.widget.EditText;
import android.widget.LinearLayout;
import android.widget.TextView;

/**
 * A remote control: shows the Kestrel running on your computer. The phone holds no keys and trades
 * nothing by itself; it keeps only the address and the browser session.
 */
public class MainActivity extends Activity {
    private static final String KEY = "origin";
    private final Handler handler = new Handler(Looper.getMainLooper());
    private String origin;
    private WebView web;
    private boolean wantsDesk;

    @Override
    protected void onCreate(Bundle state) {
        super.onCreate(state);
        origin = Address.origin(getPreferences(MODE_PRIVATE).getString(KEY, null));
        if (origin == null) showSetup("");
        else showDesk();
    }

    private void showSetup(String problem) {
        closeWeb();
        LinearLayout page = column();
        page.addView(label("KESTREL", 22, R.color.text));
        page.addView(label("Enter the address of the computer that runs Kestrel.", 15, R.color.muted));

        EditText field = new EditText(this);
        field.setId(R.id.address);
        field.setHint("https://your-computer.your-tailnet.ts.net:8444");
        field.setInputType(InputType.TYPE_CLASS_TEXT | InputType.TYPE_TEXT_VARIATION_URI);
        field.setTextColor(getColor(R.color.text));
        field.setHintTextColor(getColor(R.color.muted));
        if (origin != null) field.setText(origin);
        page.addView(field, wide());

        TextView error = label(problem, 14, R.color.error);
        error.setId(R.id.error);

        Button connect = button("Connect");
        connect.setId(R.id.connect);
        connect.setOnClickListener(v -> {
            String typed = Address.origin(field.getText().toString());
            if (typed == null) {
                error.setText("Use an https:// address, for example https://my-pc.tail1234.ts.net:8444");
                return;
            }
            origin = typed;
            getPreferences(MODE_PRIVATE).edit().putString(KEY, origin).apply();
            showDesk();
        });
        page.addView(connect, wide());
        page.addView(error);
        setContentView(page);
    }

    private void showDesk() {
        closeWeb();
        web = new WebView(this);
        web.setId(R.id.web);
        web.setBackgroundColor(getColor(R.color.bg));
        WebSettings settings = web.getSettings();
        settings.setJavaScriptEnabled(true);
        settings.setDomStorageEnabled(true);
        settings.setAllowFileAccess(false);
        settings.setAllowContentAccess(false);
        wantsDesk = true;
        web.setWebViewClient(new WebViewClient() {
            @Override
            public boolean shouldOverrideUrlLoading(WebView view, WebResourceRequest request) {
                // Nothing but the chosen computer is ever opened inside the app.
                return !Address.sameOrigin(origin, request.getUrl().toString());
            }

            @Override
            public void onReceivedSslError(WebView view, SslErrorHandler answer, SslError error) {
                answer.cancel();
                showOffline("That computer's certificate is not trusted. Use its Tailscale https address.");
            }

            @Override
            public void onReceivedError(WebView view, WebResourceRequest request, WebResourceError error) {
                if (request.isForMainFrame()) {
                    showOffline("Kestrel did not answer. Check that it is running and Tailscale is on.");
                }
            }

            @Override
            public void onPageFinished(WebView view, String url) {
                if (wantsDesk && url.equals(origin + "/")) watchForSignIn();
            }
        });
        setContentView(web);
        web.loadUrl(origin + "/hamza");
    }

    /** Signing in happens on the main dashboard; once it succeeds, go back to the desk. */
    private void watchForSignIn() {
        handler.removeCallbacksAndMessages(null);
        handler.postDelayed(new Runnable() {
            @Override
            public void run() {
                if (web == null || !wantsDesk) return;
                web.evaluateJavascript(
                        "(function(){try{var r=new XMLHttpRequest();r.open('GET','/api/session',false);r.send();"
                                + "return JSON.parse(r.responseText).authenticated===true}catch(e){return false}})()",
                        answer -> {
                            if (web != null && wantsDesk && "true".equals(answer)) {
                                wantsDesk = false;
                                web.loadUrl(origin + "/hamza");
                            }
                        });
                handler.postDelayed(this, 1500);
            }
        }, 1000);
    }

    private void showOffline(String reason) {
        closeWeb();
        LinearLayout page = column();
        page.addView(label("Not connected", 20, R.color.text));
        page.addView(label(reason, 15, R.color.muted));
        Button retry = button("Try again");
        retry.setOnClickListener(v -> showDesk());
        page.addView(retry, wide());
        Button change = button("Change address");
        change.setOnClickListener(v -> showSetup(""));
        page.addView(change, wide());
        setContentView(page);
    }

    private void closeWeb() {
        handler.removeCallbacksAndMessages(null);
        if (web != null) {
            WebView old = web;
            web = null;
            old.post(old::destroy); // may be called from the view's own callback
        }
    }

    private LinearLayout column() {
        LinearLayout page = new LinearLayout(this);
        page.setOrientation(LinearLayout.VERTICAL);
        page.setGravity(Gravity.CENTER_VERTICAL);
        int pad = dp(28);
        page.setPadding(pad, pad, pad, pad);
        page.setBackgroundColor(getColor(R.color.bg));
        return page;
    }

    private TextView label(String text, int size, int colour) {
        TextView view = new TextView(this);
        view.setText(text);
        view.setTextSize(size);
        view.setTextColor(getColor(colour));
        view.setPadding(0, dp(6), 0, dp(10));
        return view;
    }

    private Button button(String text) {
        Button view = new Button(this);
        view.setText(text);
        view.setAllCaps(false);
        view.setTextColor(getColor(R.color.on_accent));
        GradientDrawable shape = new GradientDrawable();
        shape.setColor(getColor(R.color.accent));
        shape.setCornerRadius(dp(4));
        view.setBackground(shape);
        return view;
    }

    private LinearLayout.LayoutParams wide() {
        LinearLayout.LayoutParams params = new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT);
        params.topMargin = dp(10);
        return params;
    }

    private int dp(int value) {
        return Math.round(value * getResources().getDisplayMetrics().density);
    }

    /** Back goes back inside Kestrel; from the first page it offers the address screen. */
    @Override
    @SuppressWarnings("deprecation")
    public void onBackPressed() {
        if (web != null && web.canGoBack()) web.goBack();
        else if (web != null) showSetup("");
        else super.onBackPressed();
    }

    @Override
    protected void onDestroy() {
        closeWeb();
        super.onDestroy();
    }
}
