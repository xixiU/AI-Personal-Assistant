/**
 * 管理后台侧边栏整体折叠 / 展开（数据统计、用户管理页共用）。
 * - 折叠状态以 .side-collapsed 类挂在 #layout 上，样式见 css/app.css
 * - 状态记忆在 localStorage（key: adminSideCollapsed），存储不可用时退化为不记忆
 * - 对外暴露 window.SideCollapse.set(collapsed) / isCollapsed()，供页面脚本使用
 */
(function () {
    'use strict';

    var STORAGE_KEY = 'adminSideCollapsed';
    var layout = document.getElementById('layout');
    var btn = document.getElementById('sideToggle');
    if (!layout || !btn) return;

    function readSaved() {
        try {
            return localStorage.getItem(STORAGE_KEY) === '1';
        } catch (err) {
            return false;
        }
    }

    function save(collapsed) {
        try {
            localStorage.setItem(STORAGE_KEY, collapsed ? '1' : '0');
        } catch (err) {
            /* 存储不可用时忽略 */
        }
    }

    function isCollapsed() {
        return layout.classList.contains('side-collapsed');
    }

    function apply(collapsed) {
        layout.classList.toggle('side-collapsed', collapsed);
        btn.textContent = collapsed ? '▶' : '◀';
        btn.title = collapsed ? '展开侧边栏' : '收起侧边栏';
        btn.setAttribute('aria-label', btn.title);
        btn.setAttribute('aria-expanded', collapsed ? 'false' : 'true');
    }

    function set(collapsed) {
        apply(collapsed);
        save(collapsed);
    }

    // 过渡结束后通知页面重新计算图表尺寸
    var side = layout.querySelector('.side');
    if (side) {
        side.addEventListener('transitionend', function (e) {
            if (e.propertyName === 'width') window.dispatchEvent(new Event('resize'));
        });
    }

    btn.addEventListener('click', function () { set(!isCollapsed()); });

    apply(readSaved());
    window.SideCollapse = { set: set, isCollapsed: isCollapsed };
})();
