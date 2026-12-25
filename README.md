![同花顺自选股工具 · THS Favorite CLI](docs/images/banner.png)

# THS Favorite CLI

用命令行查看和导出同花顺自选股，用一句话选股，对比清单与手机分组，并批量新建、追加、移除或删除分组。**默认只读。只有 `import`、`append`、`remove`、`delete` 加上 `--apply` 才会改动分组。** 移除股票和删除分组前必须先备份。工具不提供交易、覆盖已有分组或修改默认自选的命令。

[分组导入指南](docs/groups.md) · [浏览器与 Excel](docs/browser.md) · [架构与安全](docs/architecture.md) · [更新记录](CHANGELOG.md)

## 安装

需要 Python 3.11 或更高版本。下面的命令适用于 macOS 和 Linux。在 Windows PowerShell 中，将激活环境那一步换成 `.venv\Scripts\Activate.ps1`。

```sh
git clone https://github.com/Zenine/ths-favorite-cli.git
cd ths-favorite-cli
python3 -m venv .venv
source .venv/bin/activate
python -m pip install .
ths groups --help
ths-readonly --help
```

| 想做什么 | 从这里开始 | 需要什么 |
| --- | --- | --- |
| 查看自选股与分组 | `ths-readonly --details` | Chrome，在独立窗口登录 |
| 导出表格 | `ths-readonly --anonymous --xlsx watchlist.xlsx` | 新的文件名，分享前检查作者和自选明细 |
| 核对手机上的自建组 | `ths groups list` | 同花顺普通账号，无需 Chrome |
| 查看成员（含动态组）、名称、现价和加入以来涨跌幅 | `ths groups list --details` | 同上 |
| 增加市盈率、市值等行情，按前复权算涨跌幅 | `ths groups list --details --quotes --adjust` | 同上，除权过的股票逐只查询，较慢 |
| 对比选股清单和手机分组 | `ths groups diff 观察一.txt` | 同上 |
| 向已有分组追加股票 | `ths groups append 观察一.txt` | 同上，加 `--apply` 才写入 |
| 从分组移除股票 | `ths groups remove 移除.txt --group 观察一` | 同上，加 `--apply` 和备份才执行 |
| 删除整个分组 | `ths groups delete --group 观察一` | 同上，加 `--apply` 和备份才执行 |
| 用一句话选股 | `ths screen "市盈率小于15 近5日涨幅大于5%"` | 无需账号 |
| 在自己的分组里选股 | `ths screen "未来30天解禁" --group 观察一` | 同花顺普通账号，只读 |
| 保存分组快照，查看之后的变化 | `ths groups snapshot 旧.json`、`ths groups changes 旧.json` | 同上 |
| 用账号导出表格 | `ths groups list --xlsx watchlist.xlsx` | 同上，新的文件名 |
| 检查清单或分组压缩包 | `ths groups preflight watchlist.zip` | 联网核对代码，无需账号 |

## 第一次导入

一个 UTF-8 文本文件对应一个新组。文件名去掉 `.txt` 后就是组名，每行填写一个六位代码或股票名称，支持沪深北股票和场内 ETF。只建一个组时可以直接使用文本文件，多个组则把它们放入 ZIP 根目录。可先按[示例](docs/groups.md#准备清单)生成一份测试包。

![导入流程，从检查清单、核对旧组、预检，到显式写入和独立核验](docs/images/workflow.png)

先按[账号配置说明](docs/groups.md#在当前终端登录)准备环境变量。将下面的「已有组名」换成手机上确实存在、且不在本次导入名单里的自建组。

```sh
ths groups preflight watchlist.zip
ths groups list --anchor "已有组名"
ths groups import watchlist.zip --anchor "已有组名"
```

以上命令不写入分组。确认组名、代码和账号后，再执行下面两行。

```sh
ths groups import watchlist.zip --anchor "已有组名" --apply
ths groups verify watchlist.zip --anchor "已有组名"
```

同名普通组成员完全相同就跳过，动态组重名或成员不同则停止。新组每批最多添加 100 只，每批添加后立即回读。**写入中断可能留下空组或部分成员**，工具会提示停在哪个分组，请先查明实际状态，再按[中断处理](docs/groups.md#中断处理)操作。

## 三个命令如何配合

![浏览器只读查询、账号分组命令和选股命令的架构](docs/images/architecture.png)

浏览器查询有时能读到默认自选，却返回空的自建组列表。遇到这种情况，先用独立账号命令核对已知组名。空响应不能证明手机上没有分组。

## 开发与验证

在仓库根目录运行 `make verify`，**提交前必须全部通过**。该命令优先使用 `.venv`，另需 Make 和 Node.js 22。测试使用模拟数据和本机回环地址，不访问真实账号。Chrome 扩展需要在弹窗输入本次终端配对码，仍为实验功能，安装 Python 包不会加载扩展。各接口的真实核对结果见[接口记录](docs/archive/reviews/2026-12-25-接口覆盖核对.md)，未完成事项见[待办](TODO.md)，另见[安全说明](SECURITY.md)。

## 来源与许可

本项目参考 [sunnysab/ths-favorite](https://github.com/sunnysab/ths-favorite/tree/f81b294742b8a34b8561cd37b2a418787f10e6ab) 的认证、分组和自选协议，重新实现命令入口、浏览器读取、增量写入及核验逻辑。感谢原作者及贡献者。按 [GPL-3.0-or-later](LICENSE) 发布。

非同花顺官方产品。服务端接口可能变化，请使用本人有权管理的账号。
