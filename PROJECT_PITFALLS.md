# 项目运行与部署坑点记录

本文记录 2026-08-17 服务器部署与故障排查中遇到的问题，供后续部署、迁移和应急排查参考。

## 一、当前架构容易混淆的地方

| 位置 | 作用 |
|---|---|
| 腾讯云应用服务器 | Web、Worker、Docker Compose、Redis |
| 自有服务器 | PostgreSQL、媒体文件数据盘、NFS、WireGuard |
| WireGuard `10.66.66.1` | 腾讯云服务器的私网地址 |
| WireGuard `10.66.66.2` | 自有服务器的私网地址 |
| 腾讯云 `/mnt/kidbook-data` | NFS 客户端挂载点 |
| 容器 `/app/data` | 映射到腾讯云的 NFS 数据目录 |

注意：`10.66.66.2` 是 WireGuard 私网地址，不是自有服务器的公网 SSH 地址。公网 SSH、WireGuard 私网通信和 NFS 挂载是三套不同的问题，不能混为一谈。

## 二、最大坑点：NFS 服务端的数据盘没有挂载

### 表现

腾讯云 Docker 启动时报：

```text
error while creating mount source path '/mnt/kidbook-data':
mkdir /mnt/kidbook-data: file exists
```

之后又出现：

```text
mount.nfs4: Stale file handle
```

### 根因

自有服务器上的数据盘没有挂载到 `/data0`。`/data0` 只是系统盘上的一个普通空目录，NFS 却把它导出了。因此腾讯云挂载到的是空目录或失效的 NFS 文件句柄。

自有服务器实际数据盘信息：

```text
设备：/dev/nvme3n1p1
文件系统：xfs
UUID：14e6e05c-42fd-4eb9-a534-06c6c452b418
挂载点：/data0
```

实际数据目录为：

```text
/data0/wzh-wr/wzh-wr/data
```

### 正确修复顺序

1. 先在自有服务器挂载数据盘：

   ```bash
   sudo mount -t xfs UUID=14e6e05c-42fd-4eb9-a534-06c6c452b418 /data0
   ```

2. 确认实际数据目录存在：

   ```bash
   ls -ld /data0/wzh-wr/wzh-wr/data
   ```

3. 刷新 NFS 导出：

   ```bash
   sudo exportfs -ra
   ```

4. 在腾讯云服务器卸载旧状态并重新挂载：

   ```bash
   sudo umount -l /mnt/kidbook-data
   sudo systemctl restart 'mnt-kidbook\x2ddata.automount'
   sudo mount /mnt/kidbook-data
   ```

### 以后要避免

- 不要在腾讯云服务器上直接创建空的 `/mnt/kidbook-data` 来“绕过”错误。
- 不要在数据盘尚未挂载时启动 NFS 服务。
- 不要只修客户端；NFS 服务端数据盘、导出路径、WireGuard、客户端挂载必须按顺序检查。
- `Stale file handle` 通常不是 Docker 本身的问题，而是 NFS 服务端目录被替换、重新挂载或导出状态过期。

## 三、PostgreSQL 的实际来源容易判断错

应用的 `DATABASE_URL` 指向：

```text
10.66.66.2:5432/kidbook
```

这表示 Web 容器依赖自有服务器上的 PostgreSQL，不是腾讯云 Compose 网络中的 `postgres` 主机名。

自有服务器上实际运行的数据库容器是：

```text
kidbook-storage-postgres-1
```

而 `/data0/wzh-wr/wzh-wr/docker-compose.yml` 中的 `wzh-wr-postgres-1` 也尝试绑定：

```text
10.66.66.2:5432:5432
```

因此启动它会报：

```text
Bind for 10.66.66.2:5432 failed: port is already allocated
```

### 以后要避免

- 先确认 `DATABASE_URL` 指向哪个数据库，再决定启动哪个 Compose 服务。
- 不要为了“启动 PostgreSQL”直接启动第二套 `postgres` Compose 服务。
- 看到 `5432` 被占用时，先执行：

  ```bash
  sudo ss -lntp | grep ':5432'
  sudo docker ps -a --format 'table {{.Names}}\t{{.Status}}\t{{.Ports}}'
  ```

- “TCP 端口可连接”不等于“数据库连接可用”，还要实际执行一次 `SELECT 1`。

## 四、Docker 服务停止时，Compose 命令会产生误导

自有服务器上的 Docker 曾处于：

```text
docker.service: inactive (dead)
```

此时执行 Compose 会报：

```text
Cannot connect to the Docker daemon at unix:///var/run/docker.sock
```

恢复方式：

```bash
sudo systemctl start docker
sudo systemctl is-active docker
```

此外，普通用户可能没有访问 `/var/run/docker.sock` 的权限，需要使用 `sudo docker ...`，或者将用户加入 docker 用户组后重新登录。

## 五、容器显示 Running，不代表网站可访问

本次 Web 容器曾显示：

```text
Up ... (health: starting)
```

随后变为 `unhealthy`。Gunicorn 进程仍在运行，但 `/health` 请求会因为数据库连接超时而卡住。

### 正确检查顺序

```bash
docker compose ps
docker inspect --format '{{json .State.Health}}' kidbookai-web-1
curl -sS -D - --max-time 15 http://127.0.0.1:5000/health
```

健康接口返回 `200 OK` 且 JSON 中的 `status` 为 `ok`，才表示 Web、PostgreSQL、Redis 和隐私清理状态均正常。

### 关键经验

- `docker ps` 显示 `Up` 只代表主进程还在，不代表请求能返回。
- 健康检查超时可能是数据库连接阻塞，不一定是 Gunicorn 崩溃。
- 应分别检查：容器进程、容器内 HTTP、数据库 TCP、数据库 `SELECT 1`、公网 HTTP。

## 六、改价部署不能只同步一个文件

本次电子版价格调整为：

| 页数 | 电子版 |
|---|---:|
| 12页 | 19.9元 |
| 20页 | 29.9元 |
| 30页 | 39.9元 |
| 31页起 | 每增加1页加1元 |

纸质版价格保持不变。

改价时需要同步检查：

- 后端统一定价：`code/backend/payment/pricing.py`
- 首页展示配置：`code/frontend/templates/index.html`
- 客服提示：`code/backend/api/production_api.py`
- 测试断言：`code/tests/test_platform_flow.py`
- 价格说明：`code/README.md`

只改后端会导致支付金额正确但页面显示旧价；只改前端则会造成显示金额和实际订单金额不一致。

## 七、推荐的以后部署顺序

1. 确认自有服务器数据盘已挂载到 `/data0`。
2. 确认 `/data0/wzh-wr/wzh-wr/data` 存在且有实际内容。
3. 执行 `exportfs -ra` 刷新 NFS 导出。
4. 确认 WireGuard 服务和 `10.66.66.2` 路由正常。
5. 在腾讯云服务器重新挂载 `/mnt/kidbook-data`。
6. 确认 PostgreSQL 实际容器已运行并监听 `10.66.66.2:5432`。
7. 确认 Redis 正常运行。
8. 执行 Web 镜像构建和重启：

   ```bash
   cd ~/wzh-wr/KidBookAI
   docker compose up -d --build web
   ```

9. 依次验证：

   ```bash
   docker compose ps
   curl -sS http://127.0.0.1:5000/health
   ```

10. 最后从本机验证公网端口：

    ```powershell
    curl.exe -I --max-time 10 http://服务器公网地址:5000/health
    ```

## 八、安全与操作注意事项

- SSH/SCP 始终使用指定私钥，并添加 `-o IdentitiesOnly=yes`。
- 私钥路径、数据库密码、`.env` 和 `secrets/` 不得提交到 Git 或写入公开文档。
- 看到挂载错误时，先确认源目录和磁盘状态，再考虑卸载或重启服务。
- 不要使用 `rm -rf`、格式化磁盘或删除 Docker volume 作为第一反应。
- 任何临时挂载、测试容器和临时监听端口，验证完成后及时清理。
