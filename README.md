# 电梯安全监察调度服务

接收电梯档案、维保计划与故障处置请求，分配可过期的安全监察租约并核对回执。

运行 `make setup` 安装依赖，`make run` 启动服务。OpenAPI 规范位于 `/openapi.json`，交互式接口文档位于 `/docs`。运行 `make test` 检查服务契约。

```sh
curl http://127.0.0.1:8000/api/health
curl -X POST http://127.0.0.1:8000/api/dispatch/jobs -H 'Content-Type: application/json' -d '{"reference":"RADIO-017","message":"发送排期"}'
curl -X POST http://127.0.0.1:8000/api/dispatch/claim -H 'Content-Type: application/json' -d '{"worker":"node-01"}'
curl http://127.0.0.1:8000/api/dispatch/jobs
```

用领取响应中的 `id` 与 `token` 向 `POST /api/dispatch/jobs/{id}/ack` 发送完成回执。租约有效期为 60 秒。重复投递相同编号及内容会返回原记录，编号冲突或租约失效返回 HTTP 409。数据保存在 `backend/runtime/`。`POST /api/intake/{模块}` 按各模块的字段契约登记资料。

## 监测断传补件核定 `/api/monitor`

按电梯与采样时段核对补传材料，同一张报修下的各区间分别结清、分别派现场。

| 方法 | 路径 | 用途 |
| --- | --- | --- |
| POST | `/api/monitor/cases` | 登记原始报修并按切分点切成区间（`cut_at`/`segment_cuts`，缺省按中点切两段） |
| POST | `/api/monitor/materials` | 补送材料；同编号同内容重复补送回原记录，不重复计数 |
| POST | `/api/monitor/materials/{material_id}/correction` | 监测更正归属梯；原梯据以结清的区间转“待重核” |
| POST | `/api/monitor/cases/{case_no}/segments/{segment_no}/settle` | 结清区间（须本梯材料补齐且含可验原件），写入结清依据 |
| POST | `/api/monitor/cases/{case_no}/reopen` | 重开原报修：返回上班结清依据，把需补查区间接回原案 |
| POST | `/api/monitor/cases/{case_no}/segments/{segment_no}/checks` | 在原报修上领取该区间的现场核查 |
| POST | `/api/monitor/checks/{check_id}/evidence` | 领取人提交 GPS/证据，保留既有领取记录 |
| POST | `/api/monitor/cases/{case_no}/close` | 整张报修收口；任一区间未结清或未取证则 409 |
| POST | `/api/monitor/handover` | 交班盘点：按区间、运行量去重、两班待办汇总 |
| GET | `/api/monitor/cases/{case_no}` | 查看区间状态、缺段、计入明细、结清依据与核查 |
| GET | `/api/monitor/list/cases` | 列出报修（`?status=` 过滤） |

运行量按材料边界切小段后每段只认一份材料（原件优先），部分重叠的补传不会重复计数。缺段只能由同一台梯的材料补齐或由同区间的现场核查覆盖；B 梯材料不会关闭 A 梯区间。
