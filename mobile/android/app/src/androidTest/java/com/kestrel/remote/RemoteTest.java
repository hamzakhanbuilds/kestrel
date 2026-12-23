package com.kestrel.remote;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertNull;
import static org.junit.Assert.assertTrue;
import static org.junit.Assert.fail;

import android.graphics.Bitmap;
import android.os.SystemClock;
import android.webkit.WebView;
import android.widget.Button;
import android.widget.EditText;
import android.widget.TextView;
import androidx.test.core.app.ActivityScenario;
import androidx.test.ext.junit.runners.AndroidJUnit4;
import androidx.test.platform.app.InstrumentationRegistry;
import java.io.File;
import java.io.FileOutputStream;
import java.io.IOException;
import java.io.UncheckedIOException;
import java.util.concurrent.atomic.AtomicReference;
import org.junit.Before;
import org.junit.Test;
import org.junit.runner.RunWith;

/** Runs on an emulator against a real Kestrel on the build machine (10.0.2.2 from inside). */
@RunWith(AndroidJUnit4.class)
public class RemoteTest {
    @Before
    public void forgetTheAddress() {
        InstrumentationRegistry.getInstrumentation()
                .getTargetContext()
                .getSharedPreferences("MainActivity", 0)
                .edit()
                .clear()
                .commit();
    }

    @Test
    public void onlyHttpsAddressesAreAccepted() {
        assertEquals("https://pc.ts.net:8444", Address.origin(" PC.ts.net:8444/hamza "));
        assertEquals("https://pc.ts.net", Address.origin("https://pc.ts.net:443/"));
        assertNull(Address.origin("http://pc.ts.net"));
        assertNull(Address.origin("javascript:alert(1)"));
        assertNull(Address.origin("https://user:pw@pc.ts.net"));
        assertTrue(!Address.sameOrigin("https://pc.ts.net", "https://pc.ts.net.evil.example/"));
    }

    @Test
    public void aPlainHttpAddressIsRefusedOnScreen() {
        try (ActivityScenario<MainActivity> app = ActivityScenario.launch(MainActivity.class)) {
            app.onActivity(activity -> {
                ((EditText) activity.findViewById(R.id.address)).setText("http://10.0.2.2:8443");
                ((Button) activity.findViewById(R.id.connect)).performClick();
                String shown = ((TextView) activity.findViewById(R.id.error)).getText().toString();
                assertTrue(shown.startsWith("Use an https://"));
            });
        }
    }

    @Test
    public void connectingShowsTheDeskOfTheRunningBot() {
        try (ActivityScenario<MainActivity> app = ActivityScenario.launch(MainActivity.class)) {
            app.onActivity(activity -> {
                ((EditText) activity.findViewById(R.id.address)).setText("https://10.0.2.2:8443");
                ((Button) activity.findViewById(R.id.connect)).performClick();
            });
            AtomicReference<String> seen = new AtomicReference<>("");
            for (int i = 0; i < 90; i++) {
                SystemClock.sleep(1000);
                app.onActivity(activity -> {
                    WebView web = activity.findViewById(R.id.web);
                    if (web == null) return;
                    web.evaluateJavascript(
                            "location.pathname + ' ' + document.body.innerText",
                            seen::set);
                });
                if (seen.get().contains("/hamza") && seen.get().contains("Sign in")) {
                    SystemClock.sleep(3000);
                    saveScreen("desk.png");
                    return;
                }
            }
            fail("the desk never appeared; last seen: " + seen.get());
        }
    }

    private static void saveScreen(String name) {
        Bitmap shot = InstrumentationRegistry.getInstrumentation().getUiAutomation().takeScreenshot();
        File file = new File(InstrumentationRegistry.getInstrumentation().getTargetContext().getFilesDir(), name);
        try (FileOutputStream out = new FileOutputStream(file)) {
            shot.compress(Bitmap.CompressFormat.PNG, 100, out);
        } catch (IOException e) {
            throw new UncheckedIOException(e);
        }
    }
}
