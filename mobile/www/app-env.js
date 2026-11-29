/* Uni AI native bridge.
 *
 * 打包进 App 的界面跑在 WebView 私有协议下（iOS: capacitor://localhost，
 * Android: https://localhost），相对路径 /api/* 会打到 WebView 自身而失败，
 * cookie 也因跨站被 SameSite=Lax 拦掉。
 *
 * 这里只做两件事，不碰任何 DOM：
 *   1. 把 /api/* 改写成绝对地址 https://unis.vision/api/*
 *   2. 登录后把 token 存在本地，之后用 Authorization: Bearer 带上
 *
 * 网页端（同源）直接 return，行为完全不变。
 */
(function () {
  'use strict';

  var native = false;
  try {
    native = !!(window.Capacitor && window.Capacitor.isNativePlatform
      && window.Capacitor.isNativePlatform());
  } catch (e) { /* 老 WebView 没有 Capacitor */ }

  // Electron 桌面端用 app://local/ 私有协议加载本地界面，同样需要这套桥接。
  if (!native && location.protocol === 'app:') native = true;

  if (!native) return;

  var BASE = 'https://unis.vision';
  var TOKEN_KEY = 'uni_token';
  var origFetch = window.fetch.bind(window);

  document.documentElement.classList.add('is-native');

  function getToken() {
    try { return localStorage.getItem(TOKEN_KEY) || ''; } catch (e) { return ''; }
  }

  function setToken(value) {
    try {
      if (value) localStorage.setItem(TOKEN_KEY, value);
      else localStorage.removeItem(TOKEN_KEY);
    } catch (e) { /* 隐私模式写入失败，忽略 */ }
  }

  function absolute(url) {
    if (typeof url !== 'string') return url;
    if (url.charAt(0) === '/') return BASE + url;
    return url;
  }

  function isAuthSuccess(url) {
    return url.indexOf('/api/auth/login') === 0
      || url.indexOf('/api/auth/register') === 0
      || url.indexOf('/api/auth/passkey/login') === 0;
  }

  window.fetch = function (input, init) {
    var isRequest = !!(input && typeof input === 'object' && typeof input.url === 'string');
    var target = absolute(isRequest ? input.url : String(input));
    var options = init ? Object.assign({}, init) : {};

    var headers = new Headers(
      options.headers || (isRequest ? input.headers : undefined)
    );
    var token = getToken();
    if (token) headers.set('Authorization', 'Bearer ' + token);

    // 跨站请求带 cookie 会被 SameSite 拦掉，反而干扰服务端判断，统一不带。
    options.credentials = 'omit';
    options.headers = headers;

    var pending;
    if (isRequest) {
      // 保留原 method / body，再覆盖 header 与 credentials
      pending = origFetch(new Request(new Request(target, input), options));
    } else {
      pending = origFetch(target, options);
    }

    return pending.then(function (response) {
      if (target.indexOf('/api/auth/logout') === 0) {
        setToken('');
      } else if (isAuthSuccess(target) && response.ok) {
        response.clone().json().then(function (data) {
          if (data && typeof data.token === 'string' && data.token) setToken(data.token);
        }).catch(function () { });
      }
      return response;
    });
  };

  // App 内不需要 Service Worker（本地文件已在设备上），静默跳过注册，
  // 否则 /sw.js 在 WebView 里 404 会污染控制台、也可能缓存旧界面。
  if (navigator.serviceWorker && navigator.serviceWorker.register) {
    navigator.serviceWorker.register = function () {
      return Promise.reject(new Error('service worker disabled in native shell'));
    };
  }
})();
