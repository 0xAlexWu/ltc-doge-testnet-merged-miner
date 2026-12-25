# 莱特币测试网 + 狗狗币测试网联合挖矿

这是一个只用于测试网的轻量 CPU 联合挖矿程序。它挖莱特币测试网，并通过 AuxPoW 同时合并挖狗狗币测试网。不需要在本地运行莱特币或狗狗币全节点。

测试网币没有实际价值。不要把这里的地址或私钥用到主网。

## 环境

- macOS 或 Linux
- Python 3
- 依赖：`blake3`、`ecdsa`、`base58`

## 安装

如果是从 GitHub 克隆：

```bash
git clone https://github.com/0xAlexWu/ltc-doge-testnet-merged-miner.git
cd ltc-doge-testnet-merged-miner
python3 -m venv .venv
source .venv/bin/activate
pip install blake3 ecdsa base58
```

如果是在 Mac 的“下载”文件夹里使用已经解压好的目录：

```bash
cd ~/Downloads/ltc-doge-testnet-merged-miner
source .venv/bin/activate
```

如果还没有虚拟环境，先执行：

```bash
cd ~/Downloads/ltc-doge-testnet-merged-miner
python3 -m venv .venv
source .venv/bin/activate
pip install blake3 ecdsa base58
```

## 收款地址

仓库里的 `keys/addresses.json` 只保存公开收款地址，不包含私钥：

- 莱特币测试网：`mkHdc9HnC66aJ6wCcWNarqBREDWjQGWvW2`
- 狗狗币测试网：`nchv2NzB6R666MAbF4kKMTXNCQdShURXWw`

也可以在启动命令里用 `--ltc-address` 和 `--doge-address` 指定别的测试网地址，不必改程序。

如果要自己生成一套新的测试网地址，运行：

```bash
python gen_keys.py
```

它会写出 `keys/addresses.json` 和 `keys/testnet_keys.json`。后者包含私钥，不要提交到 GitHub。

## 启动挖矿

先按 Ctrl+C 停掉已经在运行的挖矿。然后在 Mac 上执行：

```bash
cd ~/Downloads/ltc-doge-testnet-merged-miner
source .venv/bin/activate
while true; do python -u merged_miner.py --threads 8 --submit --color always --ltc-address mkHdc9HnC66aJ6wCcWNarqBREDWjQGWvW2 --doge-address nchv2NzB6R666MAbF4kKMTXNCQdShURXWw --doge-peer 209.126.12.41 --doge-peer 107.6.94.219 --doge-peer 185.232.70.226 --max-blocks 100000 --max-seconds 86400; sleep 5; done 2>&1 | tee -a miner.log
```

如果项目是克隆到别的目录，把第一行的 `cd` 换成实际目录。

启动后，日志里应出现：

```text
DOGE payout nchv2NzB6R666MAbF4kKMTXNCQdShURXWw
```

`--doge-peer` 用来直接连接已经能连通的狗狗币测试网节点。如果本机的 DNS 种子解析到无法握手的地址，不加这些节点时可能一直停在 `no DOGE testnet peers`。

## 常用参数

- `--ltc-address`：莱特币测试网收款地址
- `--doge-address`：狗狗币测试网收款地址
- `--threads`：CPU 线程数
- `--submit`：把挖到的区块提交到测试网。不加这个参数时只在本地试挖，不广播
- `--doge-peer`：指定狗狗币测试网节点，可以重复写多次
- `--ltc-peer`：指定莱特币测试网节点，可以重复写多次
- `--no-merge`：只挖莱特币，不做狗狗币合并挖矿
- `--color always`：即使输出接到 `tee`，也保留彩色日志
- `--max-blocks` / `--max-seconds`：限制一次运行的块数或秒数

## 怎么看日志

- `is listed by the network (accepted)`：节点已经把这个块接在链上
- `NOT on the network`：这个块没有上链，程序会回到网络上的真实链顶继续挖
- `not seen on the network yet ... submitting again`：正在重连并重新提交
- `no DOGE testnet peers`：还没连上狗狗币测试网节点

为了使用测试网最低难度，候选块时间会写成上一个块时间再加一段时间。如果连续挖到很多莱特币块，链上时间会逐渐走到未来。超过当前时间大约 2 小时后，难度会回到正常难度，那时用 CPU 很难挖到。等真实时间追上后，会重新回到最低难度。

## 文件

| 文件 | 作用 |
|------|------|
| `merged_miner.py` | 主程序。默认不广播，加上 `--submit` 才会提交 |
| `common.py` | 哈希、难度、默克尔树和地址处理 |
| `p2p.py` | 莱特币和狗狗币测试网节点连接 |
| `mweb.py` | 莱特币测试网需要的 MWEB / HogEx 构造 |
| `auxpow.py` | 狗狗币合并挖矿证明 |
| `gen_keys.py` | 生成新的测试网地址和私钥 |
| `keys/addresses.json` | 只保存公开收款地址 |

## 注意

- 只用于测试网。
- 不要把 `keys/testnet_keys.json` 提交到 GitHub。
- 不要运行会覆盖现有地址的 `gen_keys.py`，除非你确实想换一套新地址。
