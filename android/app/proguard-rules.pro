# Keep JavascriptInterface methods exposed to the VibeFab WebView
-keepclassmembers class dev.zachmaddox.vibefab.VibeFabJsBridge {
    @android.webkit.JavascriptInterface <methods>;
}
-keepattributes JavascriptInterface
