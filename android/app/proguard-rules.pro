# Keep JavascriptInterface methods exposed to the SoftwareFactory WebView
-keepclassmembers class com.softwarefactory.app.SoftwareFactoryJsBridge {
    @android.webkit.JavascriptInterface <methods>;
}
-keepattributes JavascriptInterface
