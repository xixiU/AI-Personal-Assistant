/**
 * 管理后台 - 用户管理页逻辑
 * 接口全部经 AdminApi（js/admin-api.js），本文件不直接拼路径。
 */
(async function () {
    'use strict';

    var me = await App.guard();
    if (!me) return;
    document.getElementById('layout').hidden = false;

    var $ = function (id) { return document.getElementById(id); };
    var ROLE_TEXT = { admin: '管理员', user: '普通用户' };
    var PAGE_SIZE = 20;
    var state = {
        page: 1, total: 0, role: '', status: '', keyword: '',
        timeRange: 0, minInteractions: 0, sortBy: null, sortOrder: 'desc',
        users: [], selected: {}
    };
    var editing = null;   // 当前编辑的用户；null 表示新建

    $('sideName').textContent = me.display_name || me.username || '';
    $('navData').href = App.url.adminData();
    $('navUsers').href = App.url.adminUsers();
    $('logoutBtn').addEventListener('click', App.logout);

    // ---------- 弹窗 ----------
    function openModal(id) { $(id).hidden = false; }
    function closeModal(id) { $(id).hidden = true; }
    document.querySelectorAll('.modal-mask').forEach(function (mask) {
        mask.addEventListener('click', function (e) {
            if (e.target === mask || e.target.hasAttribute('data-close')) mask.hidden = true;
        });
    });
    function showSecret(title, value) {
        $('secretTitle').textContent = title;
        $('secretValue').textContent = value;
        openModal('secretModal');
    }
    $('copySecret').addEventListener('click', function () {
        var v = $('secretValue').textContent;
        if (navigator.clipboard && window.isSecureContext) {
            navigator.clipboard.writeText(v).then(function () { App.toast('已复制', 'success'); });
        } else {
            // 内网 http 环境没有 clipboard API，选中文本让用户手动复制
            var range = document.createRange();
            range.selectNodeContents($('secretValue'));
            var sel = window.getSelection(); sel.removeAllRanges(); sel.addRange(range);
            App.toast('已选中，请按 Ctrl+C 复制');
        }
    });

    // ---------- 列表 ----------
    function rowHtml(u) {
        var isSelf = u.user_id === me.user_id;
        var status = u.is_active
            ? '<span class="badge green">正常</span>'
            : '<span class="badge red">已停用</span>';
        var role = '<span class="badge ' + (u.role === 'admin' ? 'blue' : '') + '">' + App.escape(ROLE_TEXT[u.role] || u.role) + '</span>';
        var toggle = isSelf ? '' :
            '<button class="btn-link ' + (u.is_active ? 'danger' : '') + '" data-act="toggle">' + (u.is_active ? '停用' : '启用') + '</button>';
        // 只有绑定飞书（有 feishu_open_id）的用户才能接收反馈邀请
        var canInvite = !!u.feishu_open_id;
        var inviteBtn = canInvite
            ? '<button class="btn-link" data-act="invite">邀请反馈</button>'
            : '<button class="btn-link" data-act="invite" disabled title="该用户未绑定飞书，无法发送邀请">邀请反馈</button>';
        var checked = state.selected[u.feishu_open_id] ? ' checked' : '';
        var checkBox = canInvite
            ? '<input type="checkbox" class="row-check" data-act="check" data-oid="' + App.escape(u.feishu_open_id) + '"' + checked + ' aria-label="选择用户">'
            : '<input type="checkbox" disabled title="未绑定飞书">';
        return '<tr data-id="' + App.escape(u.user_id) + '">' +
            '<td class="col-check">' + checkBox + '</td>' +
            '<td>' + App.escape(u.username) + (isSelf ? ' <span class="badge">我</span>' : '') + '</td>' +
            '<td>' + App.escape(u.display_name || '—') + '</td>' +
            '<td>' + role + '</td>' +
            '<td>' + status + '</td>' +
            '<td>' + (u.feishu_bound ? '<span class="badge blue">已绑定</span>' : '<span class="badge">未绑定</span>') + '</td>' +
            '<td>' + App.escape(u.created_at || '—') + '</td>' +
            '<td>' + App.escape(u.last_login_at || '从未登录') + '</td>' +
            '<td>' + (u.interaction_count || 0) + '</td>' +
            '<td class="actions">' +
                '<button class="btn-link" data-act="edit">编辑</button>' +
                '<button class="btn-link" data-act="reset">重置密码</button>' +
                '<button class="btn-link" data-act="history">查看历史</button>' +
                inviteBtn +
                toggle +
            '</td></tr>';
    }

    function updateBatchBar() {
        var count = Object.keys(state.selected).length;
        $('selectedCount').textContent = '已选 ' + count + ' 个';
        $('batchInviteBtn').disabled = count === 0;
        // 行内勾选与表头全选同步
        var boxes = $('userRows').querySelectorAll('.row-check');
        var checkedBoxes = 0;
        boxes.forEach(function (b) { if (b.checked) checkedBoxes++; });
        $('checkAll').checked = boxes.length > 0 && checkedBoxes === boxes.length;
    }

    async function load() {
        var tbody = $('userRows');
        tbody.innerHTML = '<tr><td colspan="10" class="empty">加载中…</td></tr>';
        try {
            var r = await AdminApi.listUsers({
                page: state.page, page_size: PAGE_SIZE, role: state.role, status: state.status, keyword: state.keyword,
                time_range_days: state.timeRange, min_interactions: state.minInteractions
            });
            var users = r.users || [];
            if (state.sortBy === 'interactions') {
                var dir = state.sortOrder === 'asc' ? 1 : -1;
                users = users.slice().sort(function (a, b) {
                    return ((a.interaction_count || 0) - (b.interaction_count || 0)) * dir;
                });
            }
            state.users = users;
            state.total = r.total;
            // 清理不在当前页的选中项，避免误发
            var visible = {};
            users.forEach(function (u) { if (u.feishu_open_id) visible[u.feishu_open_id] = true; });
            Object.keys(state.selected).forEach(function (oid) {
                if (!visible[oid]) delete state.selected[oid];
            });
            tbody.innerHTML = users.length
                ? users.map(rowHtml).join('')
                : '<tr><td colspan="10" class="empty">没有符合条件的用户</td></tr>';
        } catch (err) {
            if (err.status === 401) return;
            tbody.innerHTML = '<tr><td colspan="10" class="empty">加载失败：' + App.escape(err.message) + '</td></tr>';
        }
        updateBatchBar();
        var pages = Math.max(1, Math.ceil(state.total / PAGE_SIZE));
        var filtered = !!(state.keyword || state.role || state.status || state.timeRange || state.minInteractions);
        $('pagerInfo').textContent = filtered
            ? '共 ' + state.total + ' 位用户（满足筛选条件），第 ' + state.page + ' / ' + pages + ' 页'
            : '共 ' + state.total + ' 个用户，第 ' + state.page + ' / ' + pages + ' 页';
        $('prevBtn').disabled = state.page <= 1;
        $('nextBtn').disabled = state.page >= pages;
        updateSortIcon();
    }

    function updateSortIcon() {
        var th = document.querySelector('th.sortable[data-sort="interactions"]');
        if (!th) return;
        var icon = th.querySelector('.sort-icon');
        if (!icon) return;
        icon.textContent = state.sortBy === 'interactions'
            ? (state.sortOrder === 'asc' ? '▲' : '▼')
            : '';
    }

    function search() {
        state.page = 1;
        state.keyword = $('keyword').value.trim();
        state.role = $('roleFilter').value;
        state.status = $('statusFilter').value;
        state.timeRange = parseInt($('timeRangeFilter').value, 10) || 0;
        state.minInteractions = parseInt($('minInteractions').value, 10) || 0;
        load();
    }
    $('searchBtn').addEventListener('click', search);
    $('roleFilter').addEventListener('change', search);
    $('statusFilter').addEventListener('change', search);
    $('timeRangeFilter').addEventListener('change', search);
    $('minInteractions').addEventListener('change', search);
    $('keyword').addEventListener('keydown', function (e) { if (e.key === 'Enter') search(); });
    $('prevBtn').addEventListener('click', function () { if (state.page > 1) { state.page--; load(); } });
    $('nextBtn').addEventListener('click', function () { state.page++; load(); });

    document.querySelector('th.sortable[data-sort="interactions"]').addEventListener('click', function () {
        if (state.sortBy === 'interactions') {
            state.sortOrder = state.sortOrder === 'desc' ? 'asc' : 'desc';
        } else {
            state.sortBy = 'interactions';
            state.sortOrder = 'desc';
        }
        load();
    });

    // ---------- 新建 / 编辑 ----------
    function formErr(msg) { $('userFormError').textContent = msg; $('userFormError').hidden = !msg; }

    function openUserForm(user) {
        editing = user || null;
        formErr('');
        $('userModalTitle').textContent = user ? '编辑用户' : '新建用户';
        $('fUsername').value = user ? user.username : '';
        $('fUsername').readOnly = !!user;
        $('fDisplayName').value = user ? user.display_name : '';
        $('fRole').value = user ? user.role : 'user';
        // 不能改自己的角色，避免管理员把自己降级后被锁在后台外
        $('fRole').disabled = !!(user && user.user_id === me.user_id);
        $('fPassword').value = '';
        $('pwdField').hidden = !!user;
        openModal('userModal');
        (user ? $('fDisplayName') : $('fUsername')).focus();
    }
    $('createBtn').addEventListener('click', function () { openUserForm(null); });

    $('userForm').addEventListener('submit', async function (e) {
        e.preventDefault();
        var displayName = $('fDisplayName').value.trim();
        var role = $('fRole').value;
        var btn = $('userSubmit');

        btn.disabled = true;
        try {
            if (editing) {
                var body = { display_name: displayName };
                if (editing.user_id !== me.user_id) body.role = role;
                await AdminApi.updateUser(editing.user_id, body);
                closeModal('userModal');
                App.toast('已保存', 'success');
            } else {
                var username = $('fUsername').value.trim();
                var password = $('fPassword').value.trim();
                if (username.length < 3 || username.length > 32) { btn.disabled = false; return formErr('用户名长度必须在 3–32 之间'); }
                if (password && password.length < 6) { btn.disabled = false; return formErr('初始密码至少 6 位'); }
                var body2 = { username: username, display_name: displayName, role: role };
                if (password) body2.password = password;
                var res = await AdminApi.createUser(body2);
                closeModal('userModal');
                // 后端仅在自动生成密码时返回 data.password
                if (res.data && res.data.password) showSecret('用户 ' + username + ' 的初始密码', res.data.password);
                else App.toast('用户已创建', 'success');
            }
            load();
        } catch (err) {
            if (err.status !== 401) formErr(err.message);
        } finally {
            btn.disabled = false;
        }
    });

    // ---------- 重置密码 ----------
    var resetting = null;
    function resetErr(msg) { $('resetError').textContent = msg; $('resetError').hidden = !msg; }

    $('resetForm').addEventListener('submit', async function (e) {
        e.preventDefault();
        var pwd = $('rPassword').value.trim();
        if (pwd && pwd.length < 6) return resetErr('新密码至少 6 位');
        var btn = $('resetSubmit');
        btn.disabled = true;
        try {
            var res = await AdminApi.resetPassword(resetting.user_id, pwd);
            closeModal('resetModal');
            if (res.data && res.data.password) showSecret(resetting.username + ' 的新密码', res.data.password);
            else App.toast('密码已重置', 'success');
        } catch (err) {
            if (err.status !== 401) resetErr(err.message);
        } finally {
            btn.disabled = false;
        }
    });

    // ---------- 行内操作 ----------
    $('userRows').addEventListener('change', function (e) {
        var box = e.target.closest('[data-act="check"]');
        if (!box) return;
        var oid = box.dataset.oid;
        if (box.checked) state.selected[oid] = true;
        else delete state.selected[oid];
        updateBatchBar();
    });

    $('checkAll').addEventListener('change', function () {
        var checked = $('checkAll').checked;
        $('userRows').querySelectorAll('.row-check').forEach(function (b) {
            b.checked = checked;
            var oid = b.dataset.oid;
            if (checked) state.selected[oid] = true;
            else delete state.selected[oid];
        });
        updateBatchBar();
    });

    async function inviteFeedback(openIds, triggerBtn) {
        if (!openIds.length) return;
        if (triggerBtn) triggerBtn.disabled = true;
        try {
            var res = await AdminApi.inviteFeedback(openIds);
            var d = res.data || {};
            var msg = '邀请发送完成：成功 ' + (d.success_count || 0) + ' 个，失败 ' + (d.failed_count || 0) + ' 个';
            App.toast(msg, (d.failed_count || 0) > 0 ? 'error' : 'success');
        } catch (err) {
            if (err.status !== 401) App.toast(err.message, 'error');
        } finally {
            if (triggerBtn) triggerBtn.disabled = false;
        }
    }

    $('batchInviteBtn').addEventListener('click', async function () {
        var openIds = Object.keys(state.selected);
        if (!openIds.length) return;
        if (!confirm('确定向选中的 ' + openIds.length + ' 位用户发送反馈邀请？')) return;
        await inviteFeedback(openIds, this);
        state.selected = {};
        load();
    });

    // ---------- 历史查看 ----------
    var SOURCE_TEXT = { web: 'Web', feishu: '飞书', wechat: '微信' };
    var HISTORY_PAGE_SIZE = 20;
    var HEADS = {
        history: ['时间', '用户', '来源', '问题', '回答', '反馈', ''],
        feedback: ['时间', '用户', '来源', '类型', '问题', '反馈内容', '']
    };
    var historyState = { userId: null, userName: '', tab: 'history', page: 1, total: 0, rows: [] };

    function openHistory(user) {
        if (!user) return;
        historyState.userId = user.user_id;
        historyState.userName = user.display_name || user.username;
        historyState.tab = 'history';
        historyState.page = 1;
        $('historyUserName').textContent = historyState.userName;
        $('hStartDate').value = '';
        $('hEndDate').value = '';
        $('hSource').value = '';
        $('hType').value = '';
        syncHistoryFilters();
        openModal('historyModal');
        loadHistoryDetail();
    }

    function syncHistoryFilters() {
        var onFeedback = historyState.tab === 'feedback';
        $('hType').hidden = !onFeedback;
    }

    function renderHistoryHead() {
        var heads = HEADS[historyState.tab];
        $('historyHead').innerHTML = '<tr>' + heads.map(function (h) { return '<th>' + h + '</th>'; }).join('') + '</tr>';
        var table = $('historyTable');
        table.classList.toggle('history-table', historyState.tab === 'history');
        table.classList.toggle('feedback-table', historyState.tab === 'feedback');
    }

    function userCell(r) { return App.escape(r.user_name || r.user_id || '（未关联账号）'); }

    function feedbackBadge(t) {
        if (t === 'like') return '<span class="badge green">点赞</span>';
        if (t === 'dislike') return '<span class="badge red">点踩</span>';
        return '<span class="badge">无</span>';
    }

    function renderHistoryRows() {
        var cols = HEADS[historyState.tab].length;
        if (!historyState.rows.length) {
            $('historyRows').innerHTML = '<tr><td colspan="' + cols + '" class="empty">暂无数据</td></tr>';
            return;
        }
        $('historyRows').innerHTML = historyState.rows.map(function (r, i) {
            var cells;
            if (historyState.tab === 'history') {
                cells = [
                    App.escape(r.timestamp || r.created_at),
                    userCell(r),
                    App.escape(SOURCE_TEXT[r.source] || r.source),
                    '<div class="clip">' + App.escape(r.query) + '</div>',
                    '<div class="clip">' + App.escape(r.answer) + '</div>',
                    feedbackBadge(r.feedback_type)
                ];
            } else {
                var like = r.feedback_type === 'like';
                cells = [
                    App.escape(r.timestamp || r.created_at),
                    userCell(r),
                    App.escape(SOURCE_TEXT[r.source] || r.source),
                    like ? '<span class="badge green">点赞</span>' : '<span class="badge red">点踩</span>',
                    '<div class="clip">' + App.escape(r.query) + '</div>',
                    '<div class="clip">' + App.escape(r.feedback_text || '-') + '</div>'
                ];
            }
            cells.push('<button class="btn-link" type="button" data-idx="' + i + '">详情</button>');
            return '<tr>' + cells.map(function (c) { return '<td>' + c + '</td>'; }).join('') + '</tr>';
        }).join('');
    }

    function renderHistoryPager() {
        var pages = Math.max(1, Math.ceil(historyState.total / HISTORY_PAGE_SIZE));
        $('hPagerInfo').textContent = '共 ' + historyState.total + ' 条，第 ' + historyState.page + ' / ' + pages + ' 页';
        $('hPrevBtn').disabled = historyState.page <= 1;
        $('hNextBtn').disabled = historyState.page >= pages;
    }

    async function loadHistoryDetail() {
        renderHistoryHead();
        var cols = HEADS[historyState.tab].length;
        $('historyRows').innerHTML = '<tr><td colspan="' + cols + '" class="empty">加载中…</td></tr>';

        var params = {
            page: historyState.page,
            page_size: HISTORY_PAGE_SIZE,
            user_id: historyState.userId,
            source: $('hSource').value
        };

        var startDate = $('hStartDate').value;
        var endDate = $('hEndDate').value;
        if (startDate) params.start_time = startDate;
        if (endDate) params.end_time = endDate;

        var tab = historyState.tab, page = historyState.page;
        try {
            var res;
            if (historyState.tab === 'history') {
                res = await AdminApi.chatHistory(params);
                historyState.rows = res.records;
            } else {
                params.feedback_type = $('hType').value;
                res = await AdminApi.feedback(params);
                historyState.rows = res.feedbacks;
            }
            if (tab !== historyState.tab || page !== historyState.page) return;
            historyState.total = res.total;
            renderHistoryRows();
        } catch (err) {
            if (err.status === 401) return;
            historyState.rows = [];
            historyState.total = 0;
            $('historyRows').innerHTML = '<tr><td colspan="' + cols + '" class="empty">加载失败：' + App.escape(err.message) + '</td></tr>';
        }
        renderHistoryPager();
    }

    $('historyTabs').addEventListener('click', function (e) {
        var b = e.target.closest('[data-tab]');
        if (!b) return;
        $('historyTabs').querySelectorAll('button').forEach(function (x) { x.classList.toggle('active', x === b); });
        historyState.tab = b.dataset.tab;
        historyState.page = 1;
        syncHistoryFilters();
        loadHistoryDetail();
    });

    $('hType').addEventListener('change', function () { historyState.page = 1; loadHistoryDetail(); });
    $('hSearch').addEventListener('click', function () { historyState.page = 1; loadHistoryDetail(); });
    $('hPrevBtn').addEventListener('click', function () { if (historyState.page > 1) { historyState.page--; loadHistoryDetail(); } });
    $('hNextBtn').addEventListener('click', function () { historyState.page++; loadHistoryDetail(); });

    $('historyRows').addEventListener('click', function (e) {
        var btn = e.target.closest('[data-idx]');
        if (!btn) return;
        var r = historyState.rows[+btn.dataset.idx];
        if (!r) return;

        var html =
            '<div class="field"><label>时间 / 用户 / 来源</label><div>' + App.escape(r.timestamp || r.created_at) + ' · ' + userCell(r) + ' · ' +
            App.escape(SOURCE_TEXT[r.source] || r.source) + (r.mode ? ' · 模式 ' + App.escape(r.mode) : '') + '</div></div>' +
            '<div class="field"><label>会话 ID</label><div style="font-family:var(--mono);font-size:12px">' + App.escape(r.session_id) + '</div></div>' +
            '<div class="field"><label>问题</label><div class="pre-block">' + App.escape(r.query) + '</div></div>' +
            '<div class="field"><label>回答</label><div class="pre-block">' + App.escape(r.answer) + '</div></div>' +
            (r.latency_ms != null ? '<div class="field"><label>耗时</label><div>' + App.escape(r.latency_ms) + ' ms</div></div>' : '');

        var meta = r.metadata || {};
        var docs = Array.isArray(meta.retrieved_docs) ? meta.retrieved_docs : [];
        if (docs.length > 0) {
            var docHtml = '<div class="field"><label>关联文档（' + docs.length + ' 篇）</label><div>';
            docs.forEach(function (doc) {
                var title = App.escape(doc.title || doc.token || '（无标题）');
                var link = (doc.url && /^https?:\/\//i.test(doc.url))
                    ? '<a href="' + App.escape(doc.url) + '" target="_blank" rel="noopener" style="color:#2563eb;text-decoration:none">' + title + '</a>'
                    : title;
                var score = (typeof doc.score === 'number') ? ' <span class="badge">score ' + doc.score.toFixed(3) + '</span>' : '';
                docHtml += '<div style="margin-bottom:8px">📄 ' + link + score + '</div>';
            });
            docHtml += '</div></div>';
            html += docHtml;
        } else if (meta.doc_count && meta.doc_count > 0) {
            html += '<div class="field"><label>关联文档</label><div>使用了 ' + App.escape(meta.doc_count) + ' 篇文档（该记录未采集文档明细）</div></div>';
        }

        if (historyState.tab === 'feedback') {
            html += '<div class="field"><label>反馈</label><div class="pre-block">' +
                (r.feedback_type === 'like' ? '👍 点赞' : '👎 点踩') +
                (r.feedback_text ? '\n' + App.escape(r.feedback_text) : '') + '</div></div>';
        }

        $('historyDetailBody').innerHTML = html;
        $('historyDetailModal').hidden = false;
    });

    // ---------- 行内操作增加历史查看 ----------
    $('userRows').addEventListener('click', async function (e) {
        var btn = e.target.closest('[data-act]');
        if (!btn) return;
        var id = btn.closest('tr').dataset.id;
        var user = state.users.find(function (u) { return u.user_id === id; });
        if (!user) return;

        var act = btn.dataset.act;
        if (act === 'check') return;
        if (act === 'history') {
            openHistory(user);
        } else if (act === 'edit') {
            openUserForm(user);
        } else if (act === 'reset') {
            resetting = user;
            resetErr('');
            $('resetTarget').textContent = user.username;
            $('rPassword').value = '';
            openModal('resetModal');
            $('rPassword').focus();
        } else if (act === 'invite') {
            if (!user.feishu_open_id) return;
            if (!confirm('确定向用户 ' + (user.display_name || user.username) + ' 发送反馈邀请？')) return;
            await inviteFeedback([user.feishu_open_id], btn);
        } else if (act === 'toggle') {
            var to = !user.is_active;
            if (!to && !confirm('确定停用用户 ' + user.username + '？停用后该账号无法登录。')) return;
            btn.disabled = true;
            try {
                await AdminApi.setUserActive(user.user_id, to);
                App.toast(to ? '已启用' : '已停用', 'success');
                load();
            } catch (err) {
                if (err.status !== 401) App.toast(err.message, 'error');
                btn.disabled = false;
            }
        }
    });

    load();
})();
