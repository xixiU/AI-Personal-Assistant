/**
 * 管理后台 - 数据统计页逻辑
 * 接口全部经 AdminApi（js/admin-api.js），本文件不直接拼路径。
 * 每个指标都来自后端接口，接口失败时显示错误，不填充假数据。
 */
(async function () {
    'use strict';

    var me = await App.guard();
    if (!me) return;
    document.getElementById('layout').hidden = false;

    var $ = function (id) { return document.getElementById(id); };
    var esc = App.escape;
    var PAGE_SIZE = 20;
    var SOURCE_TEXT = { web: 'Web', feishu: '飞书', wechat: '微信' };
    var SUGGESTION_SOURCE_TEXT = { manual: '直接发送', scheduled: '定时邀请' };
    var SUGGESTION_STATUS_TEXT = { pending: '待处理', processed: '已处理', closed: '已关闭' };
    var SUGGESTION_STATUS_BADGE = { pending: 'amber', processed: 'green', closed: 'blue' };
    var state = { days: 7, tab: 'history', page: 1, total: 0, rows: [] };

    $('sideName').textContent = me.display_name || me.name || me.username || '';
    $('navUsers').href = App.url.adminUsers();
    $('logoutBtn').addEventListener('click', App.logout);

    // ---------- 左侧菜单折叠 ----------
    var NAV_STORAGE_KEY = 'adminDataNavOpen';
    var navGroups = Array.prototype.slice.call(document.querySelectorAll('#sideNav .nav-group'));

    function readNavOpen() {
        try {
            var raw = localStorage.getItem(NAV_STORAGE_KEY);
            return raw ? JSON.parse(raw) : null;
        } catch (err) {
            return null;
        }
    }

    function saveNavOpen() {
        var open = {};
        navGroups.forEach(function (g) { open[g.dataset.navGroup] = g.classList.contains('open'); });
        try { localStorage.setItem(NAV_STORAGE_KEY, JSON.stringify(open)); } catch (err) { /* 存储不可用时忽略 */ }
    }

    function setNavGroupOpen(group, open) {
        group.classList.toggle('open', open);
        var toggle = group.querySelector('[data-nav-toggle]');
        if (!toggle) return;
        toggle.setAttribute('aria-expanded', open ? 'true' : 'false');
        var caret = toggle.querySelector('.nav-caret');
        if (caret) caret.textContent = open ? '▼' : '▶';
    }

    function setNavSubActive(link) {
        document.querySelectorAll('#sideNav .nav-sub a').forEach(function (a) {
            a.classList.toggle('active', a === link);
        });
    }

    var savedNavOpen = readNavOpen();
    navGroups.forEach(function (g) {
        var key = g.dataset.navGroup;
        var open = savedNavOpen && typeof savedNavOpen[key] === 'boolean' ? savedNavOpen[key] : key === 'data';
        setNavGroupOpen(g, open);
    });

    $('sideNav').addEventListener('click', function (e) {
        var toggle = e.target.closest('[data-nav-toggle]');
        if (toggle) {
            var group = toggle.closest('.nav-group');
            if (!group) return;
            setNavGroupOpen(group, !group.classList.contains('open'));
            saveNavOpen();
            return;
        }
        var subLink = e.target.closest('.nav-sub a');
        if (!subLink) return;
        var targetId = subLink.dataset.section || (subLink.dataset.tab ? 'detailCard' : '');
        if (targetId) {
            e.preventDefault();
            setNavSubActive(subLink);
            var target = $(targetId);
            if (target) target.scrollIntoView({ behavior: 'smooth', block: 'start' });
        }
        if (subLink.dataset.tab) activateDetailTab(subLink.dataset.tab);
    });

    $('detailModal').addEventListener('click', function (e) {
        if (e.target.id === 'detailModal' || e.target.hasAttribute('data-close')) $('detailModal').hidden = true;
    });

    // 加载用户列表到下拉框
    async function loadUserList() {
        try {
            var res = await AdminApi.listUsers({ page: 1, page_size: 100 });
            var users = res.users || [];
            var options = '<option value="">全部用户</option>';
            users.forEach(function (u) {
                var label = u.display_name || u.username || u.user_id;
                options += '<option value="' + esc(u.user_id) + '">' + esc(label) + '</option>';
            });
            $('fUserId').innerHTML = options;
        } catch (err) {
            console.error('加载用户列表失败:', err);
        }
    }
    loadUserList();

    function fmtNum(n) { return (n === undefined || n === null) ? '-' : Number(n).toLocaleString(); }
    function fmtRate(r) { return (r === undefined || r === null) ? '-' : (Number(r) * 100).toFixed(1) + '%'; }
    function failBox(el, err) { el.innerHTML = '<div class="empty">加载失败：' + esc(err.message) + '</div>'; }

    /**
     * 明细表的起始日期（对照表 v1 #12/#13：YYYY-MM-DD）。
     * 优先用 /api/admin/stats 返回的 range.start_date，保证与统计卡片口径一致；
     * stats 尚未返回时按本地日期推算（区间包含今天）。
     */
    var statsRange = null;
    function startTime(days) {
        if (statsRange && statsRange.days === days && statsRange.start_date) return statsRange.start_date;
        var d = new Date();
        d.setDate(d.getDate() - (days - 1));
        var p = function (n) { return String(n).padStart(2, '0'); };
        return d.getFullYear() + '-' + p(d.getMonth() + 1) + '-' + p(d.getDate());
    }

    // ---------- 统计（对照表 v1 #10：GET /api/admin/stats 一个接口返回全部）----------
    var STAT_IDS = ['sQueries', 'sActive', 'sLikeRate', 'sDislike', 'sSessions'];
    var BOX_IDS = ['trendChart', 'topList', 'topUsers', 'modeChart'];

    async function loadStats() {
        var days = state.days;
        STAT_IDS.forEach(function (id) {
            var el = $(id);
            if (el) el.textContent = '…';
        });
        BOX_IDS.forEach(function (id) {
            var el = $(id);
            if (el) el.innerHTML = '<div class="empty">加载中…</div>';
        });
        try {
            var d = await AdminApi.stats(days);
            if (days !== state.days) return;   // 用户已切换时间范围，丢弃过期结果
            var s = d.summary || {};
            statsRange = d.range ? { days: days, start_date: d.range.start_date } : null;

            $('sQueries').textContent = fmtNum(s.total_questions);
            $('sSessions').textContent = fmtNum(s.total_sessions);
            $('sActive').textContent = fmtNum(s.active_users);
            $('sUsers').textContent = '注册用户 ' + fmtNum(s.total_users);
            $('sLikeRate').textContent = fmtRate(s.like_rate);
            $('sLikeDetail').textContent = '点赞 ' + fmtNum(s.like_count) + ' / 点踩 ' + fmtNum(s.dislike_count);
            $('sDislike').textContent = fmtNum(s.dislike_count);
            $('rangeText').textContent = d.range ? (d.range.start_date + ' ~ ' + d.range.end_date) : '';

            // 多指标趋势图
            var trendData = d.trend_data || [];
            Charts.line($('trendChart'), trendData, [
                { key: 'questions', label: '问答量', color: '#2563eb' },
                { key: 'active_users', label: '活跃用户', color: '#7c3aed' },
                { key: 'likes', label: '点赞', color: '#16a34a' },
                { key: 'dislikes', label: '点踩', color: '#dc2626' }
            ]);
            Charts.bars($('topList'), d.top_questions || []);
            Charts.bars($('topUsers'), (d.top_users || []).map(function (u) {
                return { query: u.user_name || u.user_id || '（未关联账号）', count: u.count };
            }));

            // 对话模式分布饼图
            if (d.mode_distribution) {
                renderModeDistribution(d.mode_distribution);
            }
            // 来源分布已隐藏，不再渲染
        } catch (err) {
            if (err.status === 401) return;
            STAT_IDS.forEach(function (id) {
                var el = $(id);
                if (el) el.textContent = '-';
            });
            BOX_IDS.forEach(function (id) {
                var el = $(id);
                if (el) failBox(el, err);
            });
        }
    }

    // ---------- 知识库引用洞察 ----------
    var MODE_TEXT = {
        rag: 'RAG 知识库',
        agentic: '代码排查',
        operations: '运维模式',
        normal: '普通对话',
        blocked: '安全拦截',
        unknown: '未知'
    };
    var ERROR_TEXT = {
        timeout: '请求超时',
        connection: '连接失败',
        refusal: '模型拒答 (refusal)',
        auth: '认证失败',
        quota: '额度/余额不足',
        rate_limit: '限流',
        server: '服务端错误',
        api: 'API 错误',
        exception: '异常',
        not_initialized: '工具未初始化',
        unauthorized: '无运维权限'
    };
    var REASON_TEXT = {
        no_docs_retrieved: '未检索到文档',
        answer_quality_insufficient: '回答质量不足',
        refusal_after_retry: '拒答重试后仍失败',
        no_relevant_docs: '无相关文档'
    };

    function modeLabel(m) { return MODE_TEXT[m] || m; }
    function errorLabel(e) { return ERROR_TEXT[e] || e; }
    function reasonLabel(r) { return REASON_TEXT[r] || r; }

    function docLink(title, url, token) {
        var label = esc(title || token || '（无标题）');
        if (url && /^https?:\/\//i.test(url)) {
            return '<a href="' + esc(url) + '" target="_blank" rel="noopener">' + label + '</a>';
        }
        return label;
    }

    function renderBars(hostId, items, labelFn) {
        var host = $(hostId);
        if (!host) return;
        host.innerHTML = '';
        if (!items || !items.length) {
            host.innerHTML = '<div class="empty">暂无数据</div>';
            return;
        }
        var max = Math.max.apply(null, items.map(function (i) { return +i.count || 0; })) || 1;
        items.forEach(function (it) {
            var row = document.createElement('div');
            row.className = 'row';
            var q = document.createElement('div');
            q.className = 'q';
            q.textContent = labelFn(it);
            q.title = labelFn(it);
            var n = document.createElement('div');
            n.className = 'n';
            n.textContent = it.count;
            var track = document.createElement('div');
            track.className = 'track';
            var fill = document.createElement('div');
            fill.className = 'fill';
            fill.style.width = (100 * (+it.count || 0) / max) + '%';
            track.appendChild(fill);
            row.appendChild(q); row.appendChild(n); row.appendChild(track);
            host.appendChild(row);
        });
    }

    function renderKbInsights(d) {
        var fb = d.fallback || {};
        var zero = d.zero_doc || {};
        var errors = d.errors || {};
        var refs = d.doc_references || {};
        var mf = d.mode_feedback || {};
        var disliked = d.disliked_docs || {};

        $('kbRangeText').textContent = d.total_records != null
            ? ('近 ' + d.range_days + ' 天 · ' + fmtNum(d.total_records) + ' 条问答')
            : '';

        // 1. RAG 降级
        $('kbFallbackRate').textContent = fmtRate(fb.fallback_rate);
        $('kbFallbackDetail').textContent = '尝试 ' + fmtNum(fb.fallback_attempted) +
            '（' + fmtRate(fb.fallback_attempt_rate) + '）/ 成功 ' + fmtNum(fb.fallback_success) +
            ' / RAG 请求 ' + fmtNum(fb.rag_requests);
        renderBars('kbFallbackReasons', fb.reasons || [], function (it) {
            return reasonLabel(it.reason);
        });

        // 2. 零文档盲区
        $('kbZeroDoc').textContent = fmtNum(zero.total_records);
        $('kbZeroDocDetail').textContent = '去重问题 ' + fmtNum(zero.distinct_queries) + ' 个';
        var zeroRows = zero.queries || [];
        $('kbZeroDocRows').innerHTML = zeroRows.length ? zeroRows.map(function (q) {
            return '<tr>' +
                '<td><div class="clip" title="' + esc(q.query) + '">' + esc(q.query) + '</div></td>' +
                '<td>' + fmtNum(q.count) + '</td>' +
                '<td>' + esc(modeLabel(q.mode)) + '</td>' +
                '<td>' + esc(q.reason ? reasonLabel(q.reason) : '-') + '</td>' +
                '<td>' + esc(q.last_time || '-') + '</td>' +
                '</tr>';
        }).join('') : '<tr><td colspan="5" class="empty">暂无数据</td></tr>';

        // 3. 模式点踩率对比（按 record_id + user_id 去重）
        var modes = mf.modes || {};
        var modeKeys = Object.keys(modes).sort(function (a, b) {
            return (modes[b].records || 0) - (modes[a].records || 0);
        });
        $('kbModeFeedbackRows').innerHTML = modeKeys.length ? modeKeys.map(function (m) {
            var x = modes[m];
            return '<tr>' +
                '<td>' + esc(modeLabel(m)) + '</td>' +
                '<td>' + fmtNum(x.records) + '</td>' +
                '<td>' + fmtNum(x.unique_likes) + '</td>' +
                '<td>' + fmtNum(x.unique_dislikes) +
                    (x.raw_dislikes > x.unique_dislikes ? ' <span class="badge amber" title="去重前原始点踩数">原始 ' + fmtNum(x.raw_dislikes) + '</span>' : '') +
                '</td>' +
                '<td>' + fmtRate(x.dislike_rate) + '</td>' +
                '<td>' + fmtRate(x.dislike_per_record) + '</td>' +
                '</tr>';
        }).join('') : '<tr><td colspan="6" class="empty">暂无数据</td></tr>';
        $('kbDedupeHint').textContent = (mf.dedupe_rule || '') +
            (mf.raw_feedback_count != null
                ? '（原始反馈 ' + fmtNum(mf.raw_feedback_count) + ' 条，去重后 ' + fmtNum(mf.deduped_feedback_count) + ' 条）'
                : '');

        // 4. AI 调用失败原因
        $('kbErrors').textContent = fmtNum(errors.total);
        renderBars('kbErrorReasons', errors.distribution || [], function (it) {
            var byMode = it.by_mode || {};
            var parts = Object.keys(byMode).map(function (m) { return modeLabel(m) + ' ' + byMode[m]; });
            return errorLabel(it.error) + (parts.length ? '（' + parts.join('，') + '）' : '');
        });

        // 5. 文档引用
        $('kbDocs').textContent = fmtNum(refs.total_references);
        $('kbDocsDetail').textContent = '涉及 ' + fmtNum(refs.records_with_docs) + ' 条问答' +
            (refs.catalog_available ? ' / 知识库 ' + fmtNum(refs.catalog_size) + ' 篇' : ' / 文档清单不可用');
        var topDocs = refs.top || [];
        $('kbDocTopRows').innerHTML = topDocs.length ? topDocs.map(function (doc) {
            return '<tr>' +
                '<td>' + docLink(doc.title, doc.url, doc.token) + '</td>' +
                '<td>' + fmtNum(doc.count) + '</td>' +
                '<td>' + esc(doc.last_time || '-') + '</td>' +
                '</tr>';
        }).join('') : '<tr><td colspan="3" class="empty">暂无引用数据（需采集 retrieved_docs 后才产生）</td></tr>';

        var never = refs.never_referenced || [];
        var neverHint = $('kbNeverReferencedHint');
        if (!refs.catalog_available) {
            neverHint.textContent = '';
            $('kbNeverReferenced').innerHTML = '<div class="empty">知识库文档清单不可用</div>';
        } else if (!never.length) {
            neverHint.textContent = '';
            $('kbNeverReferenced').innerHTML = '<div class="empty">' +
                (refs.catalog_size ? '全部文档均有引用' : '暂无数据') + '</div>';
        } else {
            neverHint.textContent = '共 ' + fmtNum(refs.never_referenced_count) +
                ' 篇（最多显示 ' + never.length + ' 篇）';
            $('kbNeverReferenced').innerHTML = never.map(function (doc) {
                return '<div class="kb-doc-item">' + docLink(doc.title, doc.url, doc.token) + '</div>';
            }).join('');
        }

        // 6. 点踩关联文档
        var dDocs = disliked.docs || [];
        $('kbDislikedDocRows').innerHTML = dDocs.length ? dDocs.map(function (doc) {
            return '<tr>' +
                '<td>' + docLink(doc.title, doc.url, doc.token) + '</td>' +
                '<td>' + fmtNum(doc.dislike_records) + '</td>' +
                '<td>' + fmtNum(doc.retrieved_records) + '</td>' +
                '<td>' + fmtRate(doc.dislike_rate) + '</td>' +
                '</tr>';
        }).join('') : '<tr><td colspan="4" class="empty">暂无数据</td></tr>';
    }

    async function loadKbInsights() {
        var days = state.days;
        try {
            var d = await AdminApi.kbInsights(days);
            if (days !== state.days) return;   // 用户已切换时间范围，丢弃过期结果
            renderKbInsights(d);
        } catch (err) {
            if (err.status === 401) return;
            var neverHintOnErr = $('kbNeverReferencedHint');
            if (neverHintOnErr) neverHintOnErr.textContent = '';
            ['kbFallbackReasons', 'kbErrorReasons', 'kbNeverReferenced'].forEach(function (id) {
                var el = $(id);
                if (el) failBox(el, err);
            });
            ['kbModeFeedbackRows', 'kbDislikedDocRows', 'kbDocTopRows', 'kbZeroDocRows'].forEach(function (id) {
                var el = $(id);
                if (el) el.innerHTML = '<tr><td colspan="6" class="empty">加载失败：' + esc(err.message) + '</td></tr>';
            });
        }
    }

    // ---------- 词云 ----------
    async function loadWordCloud() {
        var days = state.days;
        $('wordCloud').innerHTML = '<div class="empty">加载中…</div>';
        try {
            var data = await AdminApi.wordcloud(days);
            if (days !== state.days) return;   // 用户已切换时间范围，丢弃过期结果

            if (!data || data.length === 0) {
                $('wordCloud').innerHTML = '<div class="empty">暂无数据</div>';
                return;
            }

            var chart = echarts.init($('wordCloud'));

            var option = {
                series: [{
                    type: 'wordCloud',
                    shape: 'circle',
                    sizeRange: [12, 60],
                    rotationRange: [-90, 90],
                    rotationStep: 45,
                    gridSize: 8,
                    drawOutOfBound: false,
                    textStyle: {
                        fontFamily: 'sans-serif',
                        fontWeight: 'bold',
                        color: function () {
                            var colors = ['#5470c6', '#91cc75', '#fac858', '#ee6666', '#73c0de'];
                            return colors[Math.floor(Math.random() * colors.length)];
                        }
                    },
                    data: data.map(function (item) {
                        return {
                            name: item.word,
                            value: item.count
                        };
                    })
                }]
            };

            chart.setOption(option);
        } catch (err) {
            if (err.status === 401) return;
            failBox($('wordCloud'), err);
        }
    }

    // ---------- 对话模式分布饼图 ----------
    function renderModeDistribution(data) {
        try {
            // 模式名称映射
            var MODE_LABELS = {
                'normal': '普通对话',
                'rag': 'RAG检索',
                'tool': '工具调用',
                'agentic': 'Agentic模式',
                'operations': '运维模式'
            };

            // 转换为 ECharts 数据格式
            var chartData = Object.keys(data).map(function (mode) {
                return {
                    name: MODE_LABELS[mode] || mode,
                    value: data[mode]
                };
            });

            // 如果没有数据，显示空状态
            if (chartData.length === 0) {
                $('modeChart').innerHTML = '<div class="empty">暂无数据</div>';
                return;
            }

            var chart = echarts.init($('modeChart'));

            var option = {
                tooltip: {
                    trigger: 'item',
                    formatter: '{b}: {c} ({d}%)'
                },
                legend: {
                    orient: 'vertical',
                    left: 'left',
                    top: 'center'
                },
                series: [{
                    type: 'pie',
                    radius: ['40%', '70%'],
                    center: ['60%', '50%'],
                    avoidLabelOverlap: false,
                    itemStyle: {
                        borderRadius: 10,
                        borderColor: '#fff',
                        borderWidth: 2
                    },
                    label: {
                        show: true,
                        formatter: '{b}: {d}%'
                    },
                    emphasis: {
                        label: {
                            show: true,
                            fontSize: 16,
                            fontWeight: 'bold'
                        },
                        itemStyle: {
                            shadowBlur: 10,
                            shadowOffsetX: 0,
                            shadowColor: 'rgba(0, 0, 0, 0.5)'
                        }
                    },
                    data: chartData,
                    color: ['#5470c6', '#91cc75', '#fac858', '#ee6666', '#73c0de']
                }]
            };

            chart.setOption(option);
        } catch (err) {
            console.error('渲染对话模式饼图失败:', err);
            failBox($('modeChart'), err);
        }
    }

    // ---------- 明细表 ----------
    var HEADS = {
        history: ['时间', '用户', '来源', '问题', '回答', '反馈', ''],
        feedback: ['时间', '用户', '来源', '类型', '问题', '反馈内容', ''],
        suggestion: ['时间', '用户', '来源', '状态', '建议内容', '']
    };
    var SOURCE_OPTIONS_MSG = '<option value="">全部来源</option>' +
        '<option value="web">Web</option><option value="feishu">飞书</option><option value="wechat">微信</option>';
    var SOURCE_OPTIONS_SUGGESTION = '<option value="">全部来源</option>' +
        '<option value="manual">直接发送</option><option value="scheduled">定时邀请</option>';

    function isSuggestionView() {
        return state.tab === 'suggestion';
    }

    function currentHeads() {
        return isSuggestionView() ? HEADS.suggestion : HEADS[state.tab];
    }

    /** 根据当前 tab / kind 切换筛选器可见性与来源选项 */
    var lastSourceMode = 'msg';
    function syncFilterVisibility() {
        var onFeedbackTab = state.tab === 'feedback';
        var suggestion = isSuggestionView();
        $('fType').hidden = !onFeedbackTab;
        $('fStatus').hidden = !suggestion;
        $('fKeyword').hidden = state.tab !== 'history';
        var mode = suggestion ? 'suggestion' : 'msg';
        if (mode !== lastSourceMode) {
            $('fSource').innerHTML = suggestion ? SOURCE_OPTIONS_SUGGESTION : SOURCE_OPTIONS_MSG;
            $('fSource').value = '';
            lastSourceMode = mode;
        }
    }

    function renderHead() {
        $('detailHead').innerHTML = '<tr>' + currentHeads().map(function (h) { return '<th>' + h + '</th>'; }).join('') + '</tr>';
        var table = $('detailTable');
        table.classList.toggle('suggestion-table', isSuggestionView());
        table.classList.toggle('history-table', state.tab === 'history');
        table.classList.toggle('feedback-table', state.tab === 'feedback');
    }

    function userCell(r) { return esc(r.user_name || r.user_id || '（未关联账号）'); }
    /** #12 feedback_type: 'like' | 'dislike' | null */
    function feedbackBadge(t) {
        if (t === 'like') return '<span class="badge green">点赞</span>';
        if (t === 'dislike') return '<span class="badge red">点踩</span>';
        return '<span class="badge">无</span>';
    }

    function suggestionBadge(s) {
        var label = SUGGESTION_STATUS_TEXT[s] || s || '-';
        var tone = SUGGESTION_STATUS_BADGE[s] || '';
        return '<span class="badge' + (tone ? ' ' + tone : '') + '">' + esc(label) + '</span>';
    }

    /** 表格内可点击的状态徽章（点击后弹出状态切换菜单） */
    function suggestionStatusBtn(s, idx) {
        var label = SUGGESTION_STATUS_TEXT[s] || s || '-';
        var tone = SUGGESTION_STATUS_BADGE[s] || '';
        return '<button type="button" class="badge status-badge-btn' + (tone ? ' ' + tone : '') +
            '" data-status-idx="' + idx + '" title="点击修改状态" aria-label="当前状态：' + esc(label) + '，点击修改">' +
            esc(label) + '</button>';
    }

    function renderRows() {
        var cols = currentHeads().length;
        if (!state.rows.length) {
            $('detailRows').innerHTML = '<tr><td colspan="' + cols + '" class="empty">暂无数据</td></tr>';
            return;
        }
        $('detailRows').innerHTML = state.rows.map(function (r, i) {
            var cells;
            if (state.tab === 'history') {
                cells = [
                    esc(r.timestamp || r.created_at), userCell(r), esc(SOURCE_TEXT[r.source] || r.source),
                    '<div class="clip">' + esc(r.query) + '</div>',
                    '<div class="clip">' + esc(r.answer) + '</div>',
                    feedbackBadge(r.feedback_type)
                ];
            } else if (isSuggestionView()) {
                var content = r.content || '';
                cells = [
                    esc(r.created_at || '-'), userCell(r),
                    esc(SUGGESTION_SOURCE_TEXT[r.source] || r.source || '-'),
                    suggestionStatusBtn(r.status, i),
                    '<div class="clip" title="' + esc(content) + '">' + esc(content || '-') + '</div>'
                ];
            } else {
                var like = r.feedback_type === 'like';
                cells = [
                    esc(r.timestamp || r.created_at), userCell(r), esc(SOURCE_TEXT[r.source] || r.source),
                    like ? '<span class="badge green">点赞</span>' : '<span class="badge red">点踩</span>',
                    '<div class="clip">' + esc(r.query) + '</div>',
                    '<div class="clip">' + esc(r.feedback_text || '-') + '</div>'
                ];
            }
            cells.push(
                '<button class="btn-link" type="button" data-idx="' + i + '">详情</button>' +
                '<button class="btn-link danger" type="button" data-del="' + i + '">删除</button>'
            );
            return '<tr>' + cells.map(function (c) { return '<td>' + c + '</td>'; }).join('') + '</tr>';
        }).join('');
    }

    function renderPager() {
        var pages = Math.max(1, Math.ceil(state.total / PAGE_SIZE));
        $('pagerInfo').textContent = '共 ' + state.total + ' 条，第 ' + state.page + ' / ' + pages + ' 页';
        $('prevBtn').disabled = state.page <= 1;
        $('nextBtn').disabled = state.page >= pages;
    }

    async function loadDetail() {
        renderHead();
        var cols = currentHeads().length;
        $('detailRows').innerHTML = '<tr><td colspan="' + cols + '" class="empty">加载中…</td></tr>';
        var suggestion = isSuggestionView();
        var params = {
            page: state.page,
            page_size: PAGE_SIZE,
            source: $('fSource').value,
            user_id: $('fUserId').value
        };
        // 时间区间：优先使用用户选择的日期，否则使用时间范围选项卡
        var startDate = $('fStartDate').value;
        var endDate = $('fEndDate').value;
        if (startDate) {
            params.start_time = startDate;
        } else {
            params.start_time = startTime(state.days);
        }
        if (endDate) {
            params.end_time = endDate;
        }
        var tab = state.tab, page = state.page;
        try {
            var res;
            if (state.tab === 'history') {
                params.keyword = $('fKeyword').value.trim();   // #12 支持 keyword，#13 不支持
                res = await AdminApi.chatHistory(params);
                state.rows = res.records;
            } else if (suggestion) {
                params.status = $('fStatus').value;
                res = await AdminApi.userSuggestions(params);
                state.rows = res.suggestions;
            } else {
                params.feedback_type = $('fType').value;
                res = await AdminApi.feedback(params);
                state.rows = res.feedbacks;
            }
            if (tab !== state.tab || page !== state.page) return;   // 已切换，丢弃过期结果
            state.total = res.total;
            renderRows();
        } catch (err) {
            if (err.status === 401) return;
            state.rows = [];
            state.total = 0;
            $('detailRows').innerHTML = '<tr><td colspan="' + cols + '" class="empty">加载失败：' + esc(err.message) + '</td></tr>';
        }
        renderPager();
    }

    /** 删除当前行对应的记录（问答历史 / 反馈 / 用户意见） */
    async function deleteRow(btn, idx) {
        var r = state.rows[idx];
        if (!r) return;
        var suggestion = isSuggestionView();
        var label, id, del;
        if (state.tab === 'history') {
            label = '问答'; id = r.record_id;
            del = AdminApi.deleteChatHistory;
        } else if (suggestion) {
            label = '用户意见'; id = r.suggestion_id;
            del = AdminApi.deleteUserSuggestion;
        } else {
            label = '反馈'; id = r.feedback_id;
            del = AdminApi.deleteFeedback;
        }
        if (!id) { App.toast('缺少记录 ID，无法删除', 'error'); return; }
        if (!confirm('确定删除这条' + label + '记录吗？此操作不可恢复。')) return;

        btn.disabled = true;
        try {
            await del(id);
            App.toast('删除成功', 'success');
            // 若当前页删空且不是第一页，回退一页，避免停留在空页
            if (state.rows.length <= 1 && state.page > 1) state.page--;
            await loadDetail();
        } catch (err) {
            btn.disabled = false;
            if (err.status !== 401) App.toast(err.message || '删除失败', 'error');
        }
    }

    function modalTitle() {
        if (isSuggestionView()) return '用户意见详情';
        if (state.tab === 'feedback') return '反馈详情';
        return '问答详情';
    }

    // ---------- 状态切换小菜单（用户意见） ----------
    var statusMenuIdx = -1;
    function hideStatusMenu() {
        $('statusMenu').hidden = true;
        $('statusMenu').innerHTML = '';
        statusMenuIdx = -1;
    }

    function openStatusMenu(btn, idx) {
        var r = state.rows[idx];
        if (!r) return;
        statusMenuIdx = idx;
        var cur = r.status;
        var menu = $('statusMenu');
        menu.innerHTML = ['pending', 'processed', 'closed'].map(function (s) {
            return '<button type="button" data-new-status="' + s + '"' +
                (s === cur ? ' class="active"' : '') + '>' +
                esc(SUGGESTION_STATUS_TEXT[s]) + (s === cur ? ' ✓' : '') + '</button>';
        }).join('');
        var rect = btn.getBoundingClientRect();
        menu.hidden = false;
        var left = Math.min(rect.left, window.innerWidth - menu.offsetWidth - 8);
        var top = rect.bottom + 4;
        if (top + menu.offsetHeight > window.innerHeight - 8) {
            top = rect.top - menu.offsetHeight - 4;
        }
        menu.style.left = Math.max(8, left) + 'px';
        menu.style.top = Math.max(8, top) + 'px';
    }

    async function changeSuggestionStatus(idx, newStatus) {
        var r = state.rows[idx];
        hideStatusMenu();
        if (!r || !r.suggestion_id || r.status === newStatus) return;
        try {
            var res = await AdminApi.updateUserSuggestion(r.suggestion_id, newStatus);
            var updated = (res && res.data) || null;
            r.status = (updated && updated.status) || newStatus;
            if (updated && updated.processed_at !== undefined) r.processed_at = updated.processed_at;
            if (updated && updated.admin_note !== undefined) r.admin_note = updated.admin_note;
            App.toast('状态已更新为「' + (SUGGESTION_STATUS_TEXT[r.status] || r.status) + '」', 'success');
            renderRows();
        } catch (err) {
            if (err.status !== 401) App.toast(err.message || '状态更新失败', 'error');
        }
    }

    $('statusMenu').addEventListener('click', function (e) {
        var b = e.target.closest('[data-new-status]');
        if (!b) return;
        changeSuggestionStatus(statusMenuIdx, b.dataset.newStatus);
    });
    document.addEventListener('click', function (e) {
        if ($('statusMenu').hidden) return;
        if (e.target.closest('#statusMenu') || e.target.closest('[data-status-idx]')) return;
        hideStatusMenu();
    });
    window.addEventListener('resize', hideStatusMenu);
    document.addEventListener('keydown', function (e) {
        if (e.key === 'Escape') hideStatusMenu();
    });

    $('detailRows').addEventListener('click', function (e) {
        var statusBtn = e.target.closest('[data-status-idx]');
        if (statusBtn) {
            e.stopPropagation();
            openStatusMenu(statusBtn, +statusBtn.dataset.statusIdx);
            return;
        }
        var delBtn = e.target.closest('[data-del]');
        if (delBtn) {
            deleteRow(delBtn, +delBtn.dataset.del);
            return;
        }
        var btn = e.target.closest('[data-idx]');
        if (!btn) return;
        var r = state.rows[+btn.dataset.idx];
        if (!r) return;
        $('detailModalTitle').textContent = modalTitle();
        if (isSuggestionView()) {
            var sugHtml =
                '<div class="field"><label>时间 / 用户 / 来源</label><div>' + esc(r.created_at || '-') + ' · ' + userCell(r) + ' · ' +
                esc(SUGGESTION_SOURCE_TEXT[r.source] || r.source || '-') + '</div></div>' +
                '<div class="field"><label>状态</label><div>' + suggestionBadge(r.status) + '</div></div>' +
                '<div class="field"><label>建议内容</label><div class="pre-block">' + esc(r.content || '-') + '</div></div>' +
                (r.processed_at ? '<div class="field"><label>处理时间</label><div>' + esc(r.processed_at) + '</div></div>' : '') +
                (r.admin_note ? '<div class="field"><label>管理员备注</label><div class="pre-block">' + esc(r.admin_note) + '</div></div>' : '');
            $('detailBody').innerHTML = sugHtml;
            $('detailModal').hidden = false;
            return;
        }
        var html =
            '<div class="field"><label>时间 / 用户 / 来源</label><div>' + esc(r.timestamp || r.created_at) + ' · ' + userCell(r) + ' · ' +
            esc(SOURCE_TEXT[r.source] || r.source) + (r.mode ? ' · 模式 ' + esc(r.mode) : '') + '</div></div>' +
            '<div class="field"><label>会话 ID</label><div style="font-family:var(--mono);font-size:12px">' + esc(r.session_id) + '</div></div>' +
            '<div class="field"><label>问题</label><div class="pre-block">' + esc(r.query) + '</div></div>' +
            '<div class="field"><label>回答</label><div class="pre-block">' + esc(r.answer) + '</div></div>' +
            (r.latency_ms != null ? '<div class="field"><label>耗时</label><div>' + esc(r.latency_ms) + ' ms</div></div>' : '');

        // 添加关联文档展示（metadata.retrieved_docs 由 provider 采集，含 title/url/token/score）
        var meta = r.metadata || {};
        var docs = Array.isArray(meta.retrieved_docs) ? meta.retrieved_docs : [];
        if (docs.length > 0) {
            var docHtml = '<div class="field"><label>关联文档（' + docs.length + ' 篇）</label><div>';
            docs.forEach(function (doc) {
                var title = esc(doc.title || doc.token || '（无标题）');
                var link = (doc.url && /^https?:\/\//i.test(doc.url))
                    ? '<a href="' + esc(doc.url) + '" target="_blank" rel="noopener" style="color:#2563eb;text-decoration:none">' + title + '</a>'
                    : title;
                var score = (typeof doc.score === 'number') ? ' <span class="badge">score ' + doc.score.toFixed(3) + '</span>' : '';
                docHtml += '<div style="margin-bottom:8px">📄 ' + link + score + '</div>';
            });
            docHtml += '</div></div>';
            html += docHtml;
        } else if (meta.doc_count && meta.doc_count > 0) {
            // 历史记录（采集上线前）只有 doc_count，没有 retrieved_docs
            html += '<div class="field"><label>关联文档</label><div>使用了 ' + esc(meta.doc_count) + ' 篇文档（该记录未采集文档明细）</div></div>';
        }

        if (state.tab === 'feedback') {
            html += '<div class="field"><label>反馈</label><div class="pre-block">' +
                (r.feedback_type === 'like' ? '👍 点赞' : '👎 点踩') +
                (r.feedback_text ? '\n' + esc(r.feedback_text) : '') + '</div></div>';
        }
        $('detailBody').innerHTML = html;
        $('detailModal').hidden = false;
    });

    // ---------- 交互 ----------
    $('rangeTabs').addEventListener('click', function (e) {
        var b = e.target.closest('[data-days]');
        if (!b) return;
        $('rangeTabs').querySelectorAll('button').forEach(function (x) { x.classList.toggle('active', x === b); });
        state.days = +b.dataset.days;
        state.page = 1;
        loadAll();
    });

    function activateDetailTab(tab) {
        $('detailTabs').querySelectorAll('button').forEach(function (x) {
            x.classList.toggle('active', x.dataset.tab === tab);
        });
        var navLink = document.querySelector('#sideNav .nav-sub a[data-tab="' + tab + '"]');
        if (navLink) setNavSubActive(navLink);
        if (state.tab === tab) return;
        state.tab = tab;
        state.page = 1;
        syncFilterVisibility();
        loadDetail();
    }

    $('detailTabs').addEventListener('click', function (e) {
        var b = e.target.closest('[data-tab]');
        if (!b) return;
        activateDetailTab(b.dataset.tab);
    });

    $('fStatus').addEventListener('change', function () { state.page = 1; loadDetail(); });
    $('fType').addEventListener('change', function () { state.page = 1; loadDetail(); });

    $('fSearch').addEventListener('click', function () { state.page = 1; loadDetail(); });
    ['fKeyword'].forEach(function (id) {
        $(id).addEventListener('keydown', function (e) { if (e.key === 'Enter') { state.page = 1; loadDetail(); } });
    });
    $('prevBtn').addEventListener('click', function () { if (state.page > 1) { state.page--; loadDetail(); } });
    $('nextBtn').addEventListener('click', function () { state.page++; loadDetail(); });

    function loadAll() {
        loadStats();
        loadKbInsights();
        loadWordCloud();
        loadDetail();
    }

    syncFilterVisibility();
    loadAll();
})();
