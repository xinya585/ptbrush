async function request(method, path, body) {
    const init = { method, headers: { Accept: 'application/json' } };
    if (body !== undefined) {
        init.headers['Content-Type'] = 'application/json';
        init.body = JSON.stringify(body);
    }
    const res = await fetch(path, init);
    // 401 一律跳登录页；但 /api/auth/ 这几个接口的 401 是业务语义，不是「会话过期」：
    //   login            → 密码错误，必须留给登录页显示原因，否则页面被重定向刷掉、提示全丢；
    //   change-password  → 当前密码填错，用户本来就是登录状态，跳登录页等于“改密失败被踢出去”；
    //   logout           → 会话已经过期，调用方自己会跳到登录页。
    if (res.status === 401 && !path.startsWith('/api/auth/')) {
        const from = encodeURIComponent(location.pathname + location.search);
        window.location.href = `/login?from=${from}`;
        throw new Error('未登录');
    }
    const ct = res.headers.get('content-type') || '';
    const data = ct.includes('application/json') ? await res.json() : null;
    if (!res.ok) {
        const err = new Error(data?.error || data?.message || `请求失败 (${res.status})`);
        err.status = res.status;
        err.details = data?.details;
        // 后端额外带的信息（锁定剩余秒数、还能试几次、找回密码提示）原样挂上，调用方按需用
        err.payload = data || {};
        throw err;
    }
    return data;
}

export const api = {
    get: (p) => request('GET', p),
    put: (p, b) => request('PUT', p, b),
    post: (p, b) => request('POST', p, b),
    delete: (p) => request('DELETE', p),
};
