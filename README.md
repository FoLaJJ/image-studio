# Image Studio · 图像工作室

## 为什么做这个

市面上的生图工具把模型、连接、参数、账单全摆在用户面前，小团队用起来很重。

而且团队里面有很多人都不会配置这些API的，想着出一个教程，但是想着后面可能会有更多可报销直接用的三方中转站的API啥的，让他们管理更加两头昏了。



这个项目只做一件事：**团队里有人配好生图渠道，其他人注册后直接选模型出图。**

普通用户看不到 API 密钥，也不用管充值和配置；

**能做的只有一件事：生图。**



此项目就是叫AI这里抄一点，那里抄一点的，不更新维护。

有什么需要优化的地方直接叫你们AI改源码就行了。

那些计费啥的没有仔细做，后续借鉴他们开源的就好了。

图片没有加密，只是重命名而已。



## 快速部署

需要 Ubuntu 22.04 或更新版本的服务器，以及一个已解析到该服务器的域名，ip也是可以的。

```bash
sudo bash deploy/setup.sh --domain images.example.com --email you@example.com
```

脚本会装好 Nginx 站点、申请 HTTPS 证书、启动服务，并在终端显示一次随机管理员密码。打开 `https://images.example.com/studio/` 登录，先在“生图渠道”填上游地址和密钥，再把“用户管理”里的注册码发给成员。

已有 Nginx 和 HTTPS 站点的服务器，用 `sudo bash deploy/setup.sh --existing-site`，然后在站点的 `server` 块里加一行：

```nginx
include /etc/nginx/snippets/image-studio.conf;
```

升级直接重跑同一条命令，数据和图片在 `/var/lib/image-studio/`，不会被覆盖。

### 登录防护

登录和注册默认启用 IP 与账号双重限速、失败锁定和隐藏蜜罐字段。同一 IP 十分钟内累计超过 10 次（第 11 次）404 会永久封禁；User-Agent 含 `BurpSuite` 或 `ARTEX` 也会触发应用内永久封禁。常规部署会自动安装网站专用 Fail2ban 规则，对 404 扫描 IP 同时封禁服务器 80/443 端口；SSH 的 22 端口不受这条网站规则影响。误封后在服务器执行 `sudo bash /opt/image-studio/deploy/unban-ip.sh 需要解封的IP`，同时清除应用和网站防火墙封禁。

### 密钥存储

渠道 API Key、注册邀请码、Flask `STUDIO_SECRET` 和可选 Turnstile 私钥使用 AES-256-GCM 加密；前三类敏感值在数据库或环境文件中以认证密文保存。部署主密钥单独存放于 `/etc/image-studio/channel-secrets.key`，权限为 `0640 root:image-studio`。首次启动和升级时会自动加密旧明文，并压实 SQLite/WAL 清理旧页中的可恢复明文。管理员密码使用不可逆 scrypt 哈希；登录 token 在数据库中只存 SHA-256 哈希。

此方案使用 AES-256-GCM，不是后量子密钥交换；ML-KEM 不能替代同机应用读取密钥所需的本地根密钥。加密密钥与数据库在同一服务器上：窃取单独的数据库文件时不能直接解密，但取得 root 权限或同时读到数据库与密钥的攻击者仍可解密。请把 `/etc/image-studio/channel-secrets.key` 纳入受控离线备份；丢失该密钥将无法恢复渠道 API Key、注册邀请码或解密配置项。

需要图形挑战时，可在 Cloudflare Turnstile 添加本站域名，然后把 `STUDIO_TURNSTILE_SITE_KEY` 和 `STUDIO_TURNSTILE_SECRET_KEY` 写入 `/etc/image-studio/studio.env`，每行一个变量并保持文件权限 `0600`，之后运行 `sudo systemctl restart image-studio`。两项都配置后登录和注册会要求完成 Turnstile 验证；任一项缺失时不会显示挑战组件。

让 Agent 帮忙时，把这句话改好发过去：

> 直接帮我安装这个项目，并告诉我管理员的初始化账密。项目地址：`<仓库或发布包链接>`；服务器：`<用户@地址>`；网站地址：`https://<你的域名>`。

## 说明

- 数据库和图片在 `/var/lib/image-studio/`，服务密钥在 `/etc/image-studio/studio.env`（权限 0600），应用代码归 root。
- 依赖只有 Flask、Waitress 和 Pillow。
- 本地跑测试：`python -m unittest discover -s tests`。

## 功能截图

### 普通用户看到的

普通用户拿注册码注册后登录，侧边栏只有三项：生图工作台、提示词示例、我的积分。看不到任何后台入口，也拿不到渠道密钥。

登录页，网站名称、封面图和语言切换都可以在后台改：

![登录](docs/screenshots/login.jpg)

生图工作台，选模型、写提示词、出图：

![普通用户工作台](docs/screenshots/普通用户工作台.png)

提示词示例，可以一键套用：

![提示词示例](docs/screenshots/examples.jpg)

我的积分，积分任务和分页流水：

![我的积分](docs/screenshots/points.jpg)

### 管理员多出来的

管理员登录后侧边栏多出「管理后台」七项，账号旁显示「管理员」而不是积分。

生图渠道，配置上游服务和密钥（密钥只在服务器上）：

![生图渠道](docs/screenshots/channels.jpg)

用户管理，注册码、积分任务、成员权限都在这一页：

![用户管理](docs/screenshots/users.jpg)

内容审核，命中规则可以拦截、封禁或扣积分：

![内容审核](docs/screenshots/moderation.jpg)

网站样式，改网站名称、登录页图片、站点图标、浏览器图标和头像：

![网站样式](docs/screenshots/appearance.jpg)

管理员也可以把部分后台功能授权给普通用户协管，但用户管理和账号权限不能授权。

MIT License，详见 [LICENSE](LICENSE)。


### Nginx directory-scan protection

The normal installer automatically enables the dedicated `image-studio-404` Fail2ban jail. It reads `/var/log/nginx/image-studio-security.log`, counting actual HTTP 404 responses, including missing paths outside `/studio/`. Eleven responses from the same real client IP within 600 seconds permanently block that IP on TCP ports 80 and 443. The existing SSH jail and port 22 are unchanged. Ban records persist in the Fail2ban database and are restored when its service starts. Only new log entries are counted when enabling this jail.

Inspect the website jail:

```bash
sudo fail2ban-client status image-studio-404
```

Remove both the website firewall ban and the application ban:

```bash
sudo bash /opt/image-studio/deploy/unban-ip.sh 203.0.113.10
```

Replace the example with the actual IP address. Several users behind one router, school gateway, or mobile carrier may share an IP, so one scanner can also block its neighbors. A firewall ban affects all websites served through ports 80/443 on this machine. Requests returning 200, redirects, 401, or 403 do not increase this jail's 404 count. Fail2ban reads logs asynchronously; the firewall ban can follow the eleventh response by a few seconds. Application guards cover `/studio/` immediately on subsequent requests. This feature requires a systemd-based Ubuntu/Debian host and Nginx; it is not a Windows development firewall.
