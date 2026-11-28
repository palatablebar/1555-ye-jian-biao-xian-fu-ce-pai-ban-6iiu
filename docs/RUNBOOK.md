# NIGHT SURVEY运行手册

更换班次或复算派单时使用。先确认 `/health` 返回 `ok`，再检查以下入口和凭证中的 `run_id`。

| 文档或路由 | 用途 |
|---|---|
| `sample_data/lane_samples_sample.json` | 同时提供拟合、校准、回放和当班的样例 |
| `GET /api/linebeads/overview` | 默认额度和样例处置 |
| `POST /api/linebeads/run` | 用 `capacity` 和 `strategy` 调整派单，也可同时提供 `records`、`as_of` 与 `overtime` |
| `GET /api/linebeads/stages/<环节>` | 样例的分环节核对，可传相同额度、策略、追加工位 |

导入 JSON 对象时 `records` 为 1–2500 条单据，`as_of` 为整数工日；默认第 96 日。额度接受 1–60，策略接受 `balanced` 或 `focus`，`overtime` 为班长给的追加工位，接受 0–60（默认 3）。入站异常保留于第一环节。整批缺少成熟窗口时响应 422 并给出原因。

```sh
docker compose exec -T app python -m linebeads.entry evaluate --input sample_data/lane_samples_sample.json --capacity 9 --overtime 4
```

`回放整改` 环节逐单给出漏查整改凭证：`凭证类别` 区分仅靠纠偏腾位、仅占追加工位或两者都缺不得，`占用纠偏工位` 与 `占用追加工位` 之和对平试算派工；顶部台账列明保住的实绩超线单、纠偏腾出工位和追加额度结余。

在网页筛选单号、作业区或原因，点击结果中的单号查看完整字段与处置证据。下载 JSON 可检视结果、对照原始资料摘要和模型特征版本。
