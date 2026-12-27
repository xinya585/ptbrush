async function request(method, path, body) {
    const init = { method, headers: { Accept: 'application/json' } };
    if (body !== undefined) {
        init.headers['Content-Type'] = 'application/json';
        init.body = JSON.stringify(body);
    }
    const res = await fetch(path, init);
    // 401 一律跳登录页，但登录接口自己的 401 是「密码错误」，必须留给登录页显示，
    // 否则页面会被重定向刷新，用户只能看到输入框被清空、看不到任何原因。
    if (res.status === 401 && !path.startsWith('/api/auth/login')) {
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
