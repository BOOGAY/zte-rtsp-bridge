/* 万能兜底:SSLContext.init 全信任 + 主机名放行 + WebView SSL 错误放行。
   覆盖自定义 X509TrustManager、自建 SSLContext、WebView 混合栈的场景。 */

Java.perform(function () {
    var X509TrustManager = Java.use('javax.net.ssl.X509TrustManager');
    var TrustAll = Java.registerClass({
        name: 'com.capture.TrustAllManager',
        implements: [X509TrustManager],
        methods: {
            checkClientTrusted: function (chain, authType) {},
            checkServerTrusted: function (chain, authType) {},
            getAcceptedIssuers: function () { return []; },
        },
    });

    var SSLContext = Java.use('javax.net.ssl.SSLContext');
    SSLContext.init.overload(
        '[Ljavax.net.ssl.KeyManager;', '[Ljavax.net.ssl.TrustManager;', 'java.security.SecureRandom'
    ).implementation = function (km, tm, sr) {
        send('[extra] SSLContext.init 换为全信任');
        this.init(km, [TrustAll.$new()], sr);
    };

    var WebViewClient = Java.use('android.webkit.WebViewClient');
    WebViewClient.onReceivedSslError.overload(
        'android.webkit.WebView', 'android.webkit.SslErrorHandler', 'android.net.http.SslError'
    ).implementation = function (wv, handler, error) {
        send('[extra] WebView SSL错误被放行 url=' + wv.getUrl() + ' err=' + error.getPrimaryError());
        handler.proceed();
    };

    var WebView = Java.use('android.webkit.WebView');
    WebView.loadUrl.overload('java.lang.String').implementation = function (url) {
        send('[extra] WebView.loadUrl ' + url);
        return this.loadUrl(url);
    };

    send('[extra] 兜底钩子已装');
});
