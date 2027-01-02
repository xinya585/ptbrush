// 节日皮肤：元旦 / 新年这几天给首页加一层装饰，过了窗口**自动消失**，
// 不需要为了「撤掉装饰」再发一版；也可以随时手动收起。
//
// 三个开关，优先级从高到低：
//   1) 地址栏加 `?festive=0`（临时预览，不改本地设置）
//   2) 点横幅上的「收起」→ 写 localStorage，本机在节日期内不再显示
//   3) 时间窗口：默认 2026-12-30 00:00 ~ 2027-01-16 00:00（+08:00）
//
// 只影响仪表盘顶部的那个横幅，不动配色、不动其它页面；窗口外 festiveSkin() 直接返回 null，
// 页面结构与平时完全一致（CSS 也只在 .festive-hero 上挂样式）。

const FESTIVE_START = Date.parse('2026-12-30T00:00:00+08:00');
const FESTIVE_END = Date.parse('2027-01-16T00:00:00+08:00');
const DISMISS_KEY = 'ptbrush.festive.2027.dismissed';
const DAY_MS = 86400000;

function dismissed() {
    try {
        return localStorage.getItem(DISMISS_KEY) === '1';
    } catch (e) {
        return false;  // 隐私模式 / 禁 storage：按未关闭处理，装饰照常显示
    }
}

export function dismissFestive() {
    try {
        localStorage.setItem(DISMISS_KEY, '1');
    } catch (e) {
        // 存不进去就算了，下次刷新会重新出现，不影响使用
    }
}

function inWindow(now) {
    return now >= FESTIVE_START && now < FESTIVE_END;
}

export function festiveSkin(now = Date.now()) {
    try {
        if (new URLSearchParams(window.location.search).get('festive') === '0') return null;
    } catch (e) {
        // 取不到 search 就当没加参数
    }
    if (dismissed() || !inWindow(now)) return null;

    const d = new Date(now);
    const isNewYearDay = d.getMonth() === 0 && d.getDate() === 1;
    const days = Math.max(0, Math.ceil((FESTIVE_END - now) / DAY_MS));
    return {
        title: isNewYearDay ? '2027 · 元旦快乐' : '2027 · 新年好',
        lead: '新的一年，愿出种更快、做种更稳、分享率稳步向上。',
        days,
        // 1 月 15 日之后（剩余不到 1 天）文案换成「即将收起」，免得说「还剩 0 天」让人以为坏了
        rest: days >= 1 ? `还剩 ${days} 天自动收起` : '今天过后自动收起',
    };
}
