package io.github.yanhualengluo.trip;

import android.app.Activity;
import android.content.ActivityNotFoundException;
import android.content.Intent;
import android.graphics.Insets;
import android.net.Uri;
import android.os.Build;
import android.os.Bundle;
import android.view.WindowInsets;
import android.webkit.*;
import android.widget.Toast;
import java.io.*;
import java.nio.charset.StandardCharsets;

/** Only the packaged planner runs inside this WebView. */
public class MainActivity extends Activity {
    @Override public void onCreate(Bundle saved) {
        super.onCreate(saved);
        WebView view = new WebView(this);
        setContentView(view);
        if (Build.VERSION.SDK_INT >= 35) {
            view.setOnApplyWindowInsetsListener((v, insets) -> {
                Insets pad = insets.getInsets(WindowInsets.Type.systemBars()
                        | WindowInsets.Type.displayCutout() | WindowInsets.Type.ime());
                v.setPadding(pad.left, pad.top, pad.right, pad.bottom);
                return insets;
            });
        }
        WebSettings settings = view.getSettings();
        settings.setJavaScriptEnabled(true);
        settings.setDomStorageEnabled(true);
        settings.setAllowFileAccess(false);
        settings.setAllowContentAccess(false);
        settings.setBlockNetworkLoads(true);
        view.setWebChromeClient(new WebChromeClient());
        view.addJavascriptInterface(new Object() {
            @JavascriptInterface public void send(String text) {
                if (text.length() > 100000) return;
                Intent send = new Intent(Intent.ACTION_SEND).setType("text/plain");
                send.putExtra(Intent.EXTRA_TEXT, text);
                runOnUiThread(() -> startActivity(Intent.createChooser(send, "分享当天行程")));
            }
        }, "TripShare");
        view.setWebViewClient(new WebViewClient() {
            @Override public boolean shouldOverrideUrlLoading(WebView v, WebResourceRequest r) {
                Uri uri = r.getUrl();
                if (r.isForMainFrame() && "https".equals(uri.getScheme())
                        && "uri.amap.com".equals(uri.getHost())) {
                    try {
                        startActivity(new Intent(Intent.ACTION_VIEW, uri));
                    } catch (ActivityNotFoundException error) {
                        Toast.makeText(v.getContext(), "需要浏览器或高德地图", Toast.LENGTH_SHORT).show();
                    }
                }
                return true;
            }
        });
        try (BufferedReader in = new BufferedReader(new InputStreamReader(
                getAssets().open("local.html"), StandardCharsets.UTF_8))) {
            StringBuilder page = new StringBuilder();
            String line;
            while ((line = in.readLine()) != null) page.append(line).append('\n');
            view.loadDataWithBaseURL("https://appassets.androidplatform.net/", page.toString(),
                    "text/html", "UTF-8", null);
        } catch (IOException error) {
            Toast.makeText(this, "无法读取行程页面，请重新安装。", Toast.LENGTH_LONG).show();
            finish();
        }
    }
}
