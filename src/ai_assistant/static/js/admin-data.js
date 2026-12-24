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
    var state = { days: 7, tab: 'history', page: 1, total: 0, rows: [] };

    $('sideName').textContent = me.display_name || me.name || me.username || '';
    $('navData').href = App.url.adminData();
    $('navUsers').href = App.url.adminUsers();
    $('logoutBtn').addEventListener('click', App.logout);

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
                return '<div style="padding:4px 0;font-size:13px">' + docLink(doc.title, doc.url, doc.token) + '</div>';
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
        feedback: ['时间', '用户', '来源', '类型', '问题', '反馈内容', '']
    };

    function renderHead() {
        $('detailHead').innerHTML = '<tr>' + HEADS[state.tab].map(function (h) { return '<th>' + h + '</th>'; }).join('') + '</tr>';
    }

    function userCell(r) { return esc(r.user_name || r.user_id || '（未关联账号）'); }
    /** #12 feedback_type: 'like' | 'dislike' | null */
    function feedbackBadge(t) {
        if (t === 'like') return '<span class="badge green">点赞</span>';
        if (t === 'dislike') return '<span class="badge red">点踩</span>';
        return '<span class="badge">无</span>';
    }

    function renderRows() {
        var cols = HEADS[state.tab].length;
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
            } else {
                var like = r.feedback_type === 'like';
                cells = [
                    esc(r.timestamp || r.created_at), userCell(r), esc(SOURCE_TEXT[r.source] || r.source),
                    like ? '<span class="badge green">点赞</span>' : '<span class="badge red">点踩</span>',
                    '<div class="clip">' + esc(r.query) + '</div>',
                    '<div class="clip">' + esc(r.feedback_text || '-') + '</div>'
                ];
            }
            cells.push('<button class="btn-link" type="button" data-idx="' + i + '">详情</button>');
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
        var cols = HEADS[state.tab].length;
        $('detailRows').innerHTML = '<tr><td colspan="' + cols + '" class="empty">加载中…</td></tr>';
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

    $('detailRows').addEventListener('click', function (e) {
        var btn = e.target.closest('[data-idx]');
        if (!btn) return;
        var r = state.rows[+btn.dataset.idx];
        if (!r) return;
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

    $('detailTabs').addEventListener('click', function (e) {
        var b = e.target.closest('[data-tab]');
        if (!b) return;
        $('detailTabs').querySelectorAll('button').forEach(function (x) { x.classList.toggle('active', x === b); });
        state.tab = b.dataset.tab;
        state.page = 1;
        $('fType').hidden = state.tab !== 'feedback';
        $('fKeyword').hidden = state.tab !== 'history';
        loadDetail();
    });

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

    loadAll();
})();
