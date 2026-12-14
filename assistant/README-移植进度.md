# 移植进度（对照 高效雅雅 1.3.6）

## 第 0 步：资产 — 完成
`data\` 全量拷贝（106.1MB / 2372 文件），含 LICENSE / NOTICE / ASSETS.md。

## 第 1 步：商店认人 — 完成
- `shop_reader.py`：按 `ShopReader.cs` 的“读卡片底部名字带”思路实现；名字带裁切 → 灰度 → 4x 放大 → RapidOCR → 目录匹配（宁缺勿错）。
- `test_shop.py`：批量跑实拍图，输出标注图到 `bus\shop-annot-*.jpg`。
- `shop_reader.py <图片>` 会把结果写进 `bus\shop.json`（字段：at / source / count / cards[slot,name,kind,tier,raw,score]）。

### 实测（2560×1440 无边框窗口）
- `live-r9-shop.png`：6/6 全对（灵巧涡轮手套 / 杰克 / 斯卡蒂 / Pith / 渡桥 / 莎草）。
- `live-shop-test.png`：5/5 全对（灵巧涡轮手套 / 地灵 / 褐果 / 云迹 / 云迹；0 号位是升级面板，不误报）。
- `live-r6-shop.png`：可读的 3 张全对（不屈弹射器 / 拜松 / 莎草）；另有 2 个卡位是已售出的暗图，按“宁缺勿错”跳过。
- `live-r4-shop.png`、`live-r7-shop.png`、`live-shop-r5.png`、`live-shop2.png` 实为战斗画面，不是商店；模块返回空，不算失败。

> 结论：现有样本里只有 3 张真·商店，已全部通过；后续要更多实拍才能压测 6 卡位满载与不同主题。

## 第 1.6 步：商店价格 — 完成（2026-12-08）
- `shop_reader.py` 增加 `price` 字段与 `_read_prices`：卡顶八角徽标，中心在卡左 +0.719 卡宽，纵向 1080 基准 y=804~848。
- 只跑识别模型（`use_det=False`），6 张卡约 0.14 秒；整帧约 1.5 秒。
- 圈码归一化（②→2）后取 1~99，读不出留空。
- 实测：`live-shop-test.png` 2/2/2/3/3、`live-r9-shop.png` 2/2/3/3/3/3、`live-r6-shop.png` 1/2/3，合计 14 卡全对。

### 还没做（更新）
- 卡片阶级（画面上的 I/II/III 徽标），目前 `tier` 取的是目录值，只是参考。
- Closure 主题的徽标（雅雅走 `ShopBadge.ReadAsync`），无样本未做。
- `GameUiScale.Shop()` 的自适应缩放，现在 `k=1.0` 硬编码（UI 缩放改档会整体偏移）。

## 第 1.5 步：阵容卡跟踪 — 可用（对齐 HostApi.Shop.cs）
- `track.py`：读 `bus\lineup.json`（`target` / `tracked` / `stages`），算出三种标记：
  - `key`：阶段成员里 `key:true` 的卡、装备里 `priority:true` 的卡 → 面板显示“关键”；
  - `need`：`tracked` 想抓名单 + 关键卡 → 显示“要买”；
  - `secondary`：`target` 目标盟约（SEASON）能用的候选干员，排除已上场 / 被 ban / 已在名单里的 → 显示“候选”。
  口径与雅雅一致：只摆事实，不判断该不该买。
- `shop_live.py`：截“明日方舟”窗口 → `shop_reader` 认卡 → `track` 打标 → 写 `bus\shop.json`；`--watch` 常驻，商店没开时自动空转。
- `assistant.py` 的 `_lineup`：优先吃 15 秒内的 `shop.json`，把 `key/need/secondary` 带到 `assistant.json` 的阵容页“商店命中”。
- 面板 `assistant_ui`：商店卡与“商店命中”支持 关键（金）/ 要买（金）/ 候选（蓝）三种徽标。
- 核对图：`assistant\annotate_demo.py`，输出 `bus\shop-track-demo.jpg`。

> 示例（测试阵容 target=萨尔贡，tracked=Pith/渡桥，stages 里斯卡蒂 key）：
> 斯卡蒂=KEY、Pith/渡桥=NEED、莎草=CAND，其余不标。

## 第 3 步：敌人名单 + 出怪路线 — 面板版完成（2026-12-08）
- `enemy_reader.py`（← `RoundEnemyReader.cs`）：模板 `data\EnemyPanelTitle.png` 在右上条带 90~100 档匹配定位；“敌人”名单区取绿通道、行间增量截底框、80×40 缩略图判变化、白字 inRange(185) + OCR，过滤 `x<25*s`、字高 `14~40*s`。
  - 负样本 7 张全部判“无面板”；合成帧 90/96/100 三档都读出 3 个名字。真面板样张仍缺。
- `board_recognizer.py`（← `BoardRecognizer.cs`）：400 宽缩图 + 4 角单应投影 + 90 格点采样；普通回合 36+54 组参数搜索，trimmed≤11 且 gap≥5 才认。
  - `live-battle-r4.png` → m02 / 7.15 分 / gap 8.24 通过（342ms）；商店展开帧判拒绝。
- `routes.py`（← `BoardRouteStore.cs`）：模式+回合→关卡→`maps[map].levels[level]` 的 routes；`filter_motions` 按本回合敌人名单留 walk/fly；`read_mode` 读左上“终极模拟”，`boss_id_from_name` 把“矩兽”映射成 boss_17。
- `shop_live.py`：每帧读敌人（约 10ms，变了才 OCR）；`overlay.routes` 开启时每 3 秒认棋盘并写 `bus\routes.json`；商店 OCR 前加 `has_cards` 闸门（0.1ms）。
- `assistant.py::_enemies` + `assistant_ui::renderEnemies`：面板显示本回合敌人 chip 与 12×5 小棋盘折线（walk 青 / fly 金虚线 / boss 红），附识别分。
- 验收图：`bus\route-m02-r4.png`（格坐标示意）、`bus\panel-enemy-route.png`（面板截图）。

## 第 2 步起
站位棋子（`FieldReader` / `FieldTracker` / `SpriteMatcher` + `sprite-model.onnx`）→ 决策 → 插件接入 → 内存收敛，均未开工。


## 第 5 步 经济与等级读数（2026-12-08）

- `assistant\economy_reader.py`：照 `EconomyReader.cs` 读回合 / 资金 / LEVEL / 等级 / 升级价。
- `assistant\shop_live.py` 增加 `EconomyPublisher`，商店开着时每 2 秒读一次，写 `bus\economy.json`。
- `assistant.py` 优先采用 10 秒内的 `economy.json`，回合不一致时清掉旧推算。
- 验收：`live-r9-shop` 9/6/5/11，`live-shop-test` 4/0/2/7；`live-r6-shop`（盟约升级卡商店）等级读不出。
- 稳态 0.30 秒/帧；冷启动约 6 秒。Closure 主题、已满级、升级进度、休整页控件未做。

## 第 6 步 盟约顶栏（2026-12-08）

- `assistant\covenant_reader.py`：照 `CovenantBarReader.cs`，蓝/白外圈定位、名字 OCR（只跑 rec）、罗马档位、24×32 层数模板。
- `bus\covenant.json` → `assistant.py::_covenant_live(15s)`，非空时覆盖 `traits`。
- 7 张官方样本全过；`550/1785/2015` 按源逻辑 skipped。
- 活窗口 `live-r9-shop` 6 项、`live-r6-shop` 7 项；缺坚守/第 8 格。

## 第 7 步 自选编队（2026-12-08）

- `assistant\custom_pick_reader.py`：标题“确定自选编队”、最终页“已选择”、选择页 0/2 计数、禁用角标名字恢复。
- 最终页 4/4；选择页 6 格 5 名对，槽 3「望」OCR 不识别；`isFinal` 才写 `bus\custom_picks.json`。

## 第 8 步 策略（2026-12-08）

- `assistant\strategy_reader.py`：32×32 圆内灰度相关头像、UI90/UI100 两套策略格、结果页 OCR。
- `strategy-board.jpg` 与 `strategy-selection.jpg` 均为 `band_mech`，通过。
- `read_options` 无网格实拍，只做代码移植。

## 第 9 步 禁用盟约 + 编队卡名（2026-12-08）

- `assistant\ban_covenant_reader.py`：绿色占比判可用/禁用，核心 10 + 附加 16 图标网格，OCR 名字绑列，合并标签拆分。
- `ban-sample-1920x1080.png` 与 `ban-sample-2-1920x1080.png` 禁用项与测试期望全对；非禁用页 0.08s 退出。
- `assistant\roster_reader.py`：编队页卡名 + N/12，6 列 × 2 行；4 张样本卡名与雅雅期望一致（右侧残卡不计）。
- `bus\banned.json` / `bus\roster.json` → `assistant.py` 的 `match.bannedCovenants` / `match.roster`；面板“盟约”红色禁用 chip、“开局”我方名单。
- `track.compute` 读 banned，排除候选干员。
- 未搬：干员头像禁用页（模板取景与截图不一致，分数不达标）；编队皮肤/技能/模组/潜能。

## 第 10 步 HUD 生命值（2026-12-08）

- `assistant\vitals_reader.py`：照 `CollectionHudReader.Health`，绿/高亮双掩膜找塔，塔右数字 rec-only；数字缩略图不变不 OCR。
- `shop_live.py::VitalsPublisher` 每 2 秒看一次，写 `bus\vitals.json`。
- `assistant.py::_vitals` + 面板“资金/商店”第 5 格“生命”。
- 验收：`live-r9-shop` 3、`live-shop-test` 23、`live-r6-shop` 18；回合牌 9/4 通过；稳态 0ms。
- 未搬：结算页评分/漏怪/奖杯；绿塔主题无活样本。

## 第 11 步 陪玩简报降权重（2026-12-08）

- `pat\brief.py`：商店证据不再列卡名；简报“现在”不再列核心盟约/层数。
- `dsh-pat\index.js`：自动背景删掉核心/附加盟约与层数，只留敌方领袖；细节改为按需 `pat_look` / `pat_assistant_panel`。
- 未活对局验证；`index.js` 需重启 DSH。

## 第 12 步 结算页（2026-12-08）

- `assistant\result_reader.py`：照 `CollectionHudReader.ReadResult`，汇总页读到达回合/奖杯/评分/名次/漏怪；终局页读通关与压暗生命。
- `shop_live.py::ResultPublisher` 非商店每 5 秒试一次，写 `bus\result.json`。
- `assistant.py::_result` + 面板结算摘要。
- 验收：`collection-summary` 15/奖杯 5，`collection-victory` true/生命 29，与雅雅测试期望一致。
- 未验：失败页、评分/名次/漏怪实拍。

## 第 13 步 场上认人（2026-12-08）

- `assistant\field_reader.py`：照 `FieldReader.ReadCells`，棋盘投影 + 6 阶角标 NCC + `sprite-model.onnx` 认名；首排被盟约栏遮住时用下半角标做证据。
- `shop_live.py::FieldPublisher` 非商店每 5 秒读一次，写 `bus\field.json`。
- `assistant.py::_field`（10 秒）+ 面板 7×4 小棋盘，只报格位/阶级/名字。
- 验收：`test_field.py` 四张 `field-368-*` 样本格位+阶级全对；单帧约 2 秒。
- 未搬：`FieldTracker` 跨帧身份跟踪、召唤物/装备/问号、站位推荐；姓名未逐个人工校对。



## 第 14 步 撤回场上棋盘 + 敌人提醒（2026-12-09）

- 面板删除「场上 / 小棋盘」卡片与 `renderField`；`features.field=false`。
- `shop_live.py` 移除 `FieldPublisher` 实例化与每 5 秒调用；`field_reader.py` / `test_field.py` 只留诊断。
- 新增 `assistant\enemy_alert.py`：关注名单命中写 `bus\enemy-alert.json`，名单/冷却内不重复。
- `bus\enemy-alert-config.json`：`enabled/names/bosses/cooldownSec`；默认 `bosses=true`。
- `dsh-pat\index.js` 合成 `enemy-alert` 事件，`normal/chatty/max` 可唤醒，`quiet` 不叫；`brief.py` 只写事实。
- 验收：`enemy-selftest` 3 个名字；临时关注「暴鸽」命中一次、冷却内不重复；语法检查通过。
- 未验：活窗口敌人面板、DSH 重启后的实际唤醒。
