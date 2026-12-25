![同花顺自选股工具 · THS Favorite CLI](docs/images/banner.png)

# THS Favorite CLI

用命令行读取同花顺自选股、导出 Excel，或把多份股票代码清单分别建成自选分组。**默认只读。只有 `ths groups import` 加上 `--apply` 才会新建分组并追加成员。** 工具不提供交易、删组、覆盖已有分组或修改默认自选的命令。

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
| 查看成员、名称、现价和加入以来涨跌幅 | `ths groups list --details` | 同上 |
| 对比选股清单和手机分组 | `ths groups diff 观察一.txt` | 同上 |
| 用账号导出表格 | `ths groups list --xlsx watchlist.xlsx` | 同上，新的文件名 |
| 检查分组压缩包 | `ths groups preflight watchlist.zip` | 访问登录公钥接口，无需账号 |

## 第一次导入

一个 UTF-8 文本文件对应一个新组。文件名去掉 `.txt` 后就是组名，每行填写一个六位沪深股票代码。把文本文件直接放入 ZIP 根目录。可先按[示例](docs/groups.md#准备清单)生成一份测试包。

![导入流程，从检查压缩包、核对旧组、预检，到显式写入和独立核验](docs/images/workflow.png)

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

同名普通组成员完全相同就跳过，动态组重名或成员不同则停止。新组逐只添加，每次添加后立即回读。**写入中断可能留下部分成员**，请先查明实际状态，再按[中断处理](docs/groups.md#中断处理)操作。

## 两种入口如何配合

![浏览器只读查询与独立账号分组命令的架构](docs/images/architecture.png)

浏览器查询有时能读到默认自选，却返回空的自建组列表。遇到这种情况，先用独立账号命令核对已知组名。空响应不能证明手机上没有分组。

## 开发与验证

在仓库根目录运行 `make verify`，**提交前必须全部通过**。该命令优先使用 `.venv`，另需 Make 和 Node.js 22。测试使用模拟数据和本机回环地址，不访问真实账号。Chrome 扩展需要在弹窗输入本次终端配对码，仍为实验功能，安装 Python 包不会加载扩展。参见[验证范围](TODO.md)和[安全说明](SECURITY.md)。

## 来源与许可

本项目参考 [sunnysab/ths-favorite](https://github.com/sunnysab/ths-favorite/tree/f81b294742b8a34b8561cd37b2a418787f10e6ab) 的认证、分组和自选协议，重新实现命令入口、浏览器读取、增量写入及核验逻辑。感谢原作者及贡献者。按 [GPL-3.0-or-later](LICENSE) 发布。

非同花顺官方产品。服务端接口可能变化，请使用本人有权管理的账号。
