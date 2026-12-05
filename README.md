<p align="center">
  <img src="web/public/icon.svg" alt="PikTidy" width="56" height="56" />
</p>

<h1 align="center">PikTidy</h1>

<p align="center">
  一个自用的搜片 & 云盘整理小工具，配合 OpenList + PikPak 离线下载使用。
</p>

## 它是干嘛的

平时懒得手动找磁力、丢离线、下完再一个个改名挪文件夹，就顺手写了这么个小面板，把「搜片 → 离线下载 → 自动归档 → 找字幕」串在一起：

- **搜资源 / 贴磁力**：直接搜 Sukebei、Nyaa，或者粘贴磁力链接，挑好版本就能丢给 OpenList 里的 PikPak 离线。
- **自动整理 & 字幕**：下完自动把视频归档到你设好的分类目录（按作品、演员或剧集季数），顺手也能搜字幕或上传本地字幕。
- **追更新作**：按演员或剧集加订阅（支持 R18.dev、自建 MetaTube、TVmaze、Bangumi），有新作出来直接挑版本下。
- **自带代理配置**：支持填 HTTP/SOCKS5 代理、单条节点或机场订阅（内置 mihomo），搜外网资源不用折腾系统代理。

> [!NOTE]
> 这是个人自用整理出来的小工具，功能都围绕自己的使用习惯来做；运行需要配合一个已经挂载好原生 PikPak 存储的 [OpenList](https://github.com/OpenListTeam/OpenList) 服务。

## 怎么部署

### 方式一：Docker（推荐）

```bash
git clone https://github.com/mmyysnd/PikTidy.git
cd PikTidy

docker compose build
# 首次运行先设一个登录密码
docker compose run --rm piktidy init-password
docker compose up -d
```

启动后默认监听本机 `http://127.0.0.1:8090`。如果需要挂公网域名通过 HTTPS 反向代理访问，复制 `.env.example` 为 `.env`，把里面的 `PIKTIDY_PUBLIC_ORIGIN`、`PIKTIDY_ALLOWED_HOSTS` 和 `PIKTIDY_TRUSTED_PROXIES` 按自己的域名和反代地址填上再启动即可。

### 方式二：Windows 本机直接跑

提前装好 **Python 3.12+** 和 **Node.js 24 LTS**，然后：

1. 双击根目录的 **`Start PikTidy.cmd`**，首次运行会自动建虚拟环境、装依赖、打包前端，完成后自动打开 `http://127.0.0.1:8090`。
2. 仅监听本机地址，本机用不需要先设密码；关掉浏览器后后台也会继续下载和整理。
3. 想停服务时双击 **`Stop PikTidy.cmd`** 就行，没跑完的任务下次启动会接着来。

想在前台看日志或者换端口，可以用 PowerShell 跑：

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\tools\Start-PikTidy.ps1 -Foreground -Port 8091
```

## 怎么上手

1. **连云盘**：打开页面进 **设置 → 云盘与目录**，填好 OpenList 地址和 Token，选好「临时下载目录」以及你想用的分类目录（临时目录和成品目录不要互相嵌套）。
2. **配代理（按需）**：如果搜资源或查发行信息需要外网环境，去 **设置 → 资源与发行来源** 填代理地址、节点或订阅链接；OpenList 和自建 MetaTube 默认直连，不走搜索代理。
3. **开搜**：回到 **找资源** 搜片名、演员、番号或者直接粘贴磁力，选好版本点下载，剩下的交给后台慢慢下完整理就行。

## 如何使用追更

1. 点左侧 **追更 → 添加订阅**，可以按**演员**或**剧集**加订阅（支持 R18.dev、MetaTube/FANZA、TVmaze、Bangumi），设置好起始日期或季集过滤后，点 **检查更新** 就会自动拉取新作并帮你搜好对应磁力版本，挑一个点下载就行。
2. **建议配合自建 MetaTube 后端**：R18.dev 虽然开箱即用，但更新节奏偏慢且要下载本地片库索引；如果主要追演员新作，建议自己另外部署一个 [MetaTube](https://github.com/metatube-sdk/metatube-server) 后端，在 **设置 → 资源与发行来源** 填上服务地址和 Token，抓新作和信息会更稳更快。
3. **关于启动脚本**：PikTidy 本身不内置 MetaTube；Windows 下的 `tools/Start-PikTidy.ps1` 只是预留了顺带拉起本机 `metatube-server-windows-amd64.exe` 的参数（传入 `-MetaTubeDir` 或设环境变量 `PIKTIDY_METATUBE_DIR` 才会生效，不配就不启动）。
