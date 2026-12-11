# CI：打 tag 自动构建并推送 ACR

仓库使用 GitHub Actions。每次向 GitHub **推送 tag**（任何 tag）都会触发
[`.github/workflows/release-image.yml`](../.github/workflows/release-image.yml)：

1. checkout tag 对应的提交；
2. 用 Buildx 构建 `linux/amd64` 镜像并 `--load` 到本机 Docker daemon
   （与 `Dockerfile` / `docker-compose.yml` 相同）；
3. 用 `docker push` 逐个 tag 推送到阿里云 ACR：
   `crpi-d990qy21vgojj2m7.cn-heyuan.personal.cr.aliyuncs.com/zyzs/zportico`

普通分支 push 和 Pull Request **不会**触发该工作流。

## 一次性准备

### 1. ACR 仓库

在阿里云「容器镜像服务 → 个人实例」（地域：**cn-heyuan**）中确认：

- 命名空间：`zyzs`
- 仓库：`zportico`

仓库地址应与工作流里的 `IMAGE_NAME` 一致。若仓库还没有，先在控制台创建（私有即可）。

### 2. GitHub Secrets

在 GitHub 仓库 **Settings → Secrets and variables → Actions** 添加：

| Secret | 值 |
| --- | --- |
| `ALIYUN_ACR_USERNAME` | ACR 访问凭证里的用户名（阿里云账号或 RAM 用户） |
| `ALIYUN_ACR_PASSWORD` | ACR 访问凭证里设置的固定密码（不是阿里云登录密码） |

建议用只授予该 ACR 仓库推送权限的 RAM 用户，密码定期轮换；泄露后立即在
ACR 控制台重置访问凭证并更新 Secret。

## 发布

```bash
git tag v0.1.0
git push origin v0.1.0
```

推送后在仓库 **Actions → Release image to Aliyun ACR** 查看进度；成功时 Job Summary
会列出镜像 tag 与 digest。

镜像 tag：

- `v0.1.0`（即 Git tag 名；含 `/` 的 tag 会被 metadata-action 规范化成 `-`）
- `latest`（每次 tag 都会移动）

拉取：

```bash
docker pull crpi-d990qy21vgojj2m7.cn-heyuan.personal.cr.aliyuncs.com/zyzs/zportico:v0.1.0
```

## 为什么用 `docker push` 而不是 Buildx 直推

实测 Buildx 直推（`push: true`）在 ACR 个人版上会卡在 `exporting to image`，
60 分钟超时被取消；构建本身已经完成。现在改成：

```yaml
docker/build-push-action  # load: true，只构建
docker push               # 独立步骤，逐 tag 推送
docker buildx imagetools inspect  # 回读 manifest
```

这与 `riscv-sim` 仓库的做法一致（同一个 ACR、同一个 GitHub runner）。
本项目镜像压缩后约 **210MB / 13 层**，v0.1.4 已用该路径成功推送。

## 推送大层卡住时

GitHub runner 推公共 ACR 端点时，数百 MB 的依赖层可能长时间没有进度。项目已把 Dockerfile
拆成「依赖层（只依赖 pyproject）→ 源码层」：改业务代码只重推小层；首次/依赖变更时仍可能较慢。
若 CI 长时间停在 `Push image to ACR`，可在 `ali_hy`（同地域）用 VPC 端点构建并推送，
再执行 `/opt/zportico/update.sh`，不必阻塞发布。

## 工作流细节

- 运行环境：`ubuntu-24.04`（GitHub 托管）+ `docker/setup-buildx-action`；
- 平台：仅 `linux/amd64`（与当前 bubblewrap / 镜像验证环境一致）；
- 缓存：`type=gha`，重复构建会复用 npm/pip 层；
- `provenance: false`：ACR 个人版对 attestation manifest 支持不一，保持单 manifest；
- 构建失败（源码、npm/pip、登录、推送）都会让工作流红灯，不会产生半成品 tag；
- 失败历史：`v0.1.0`–`v0.1.2` 因 ACR 登录 401，`v0.1.3` 因 Buildx 直推超时；
  这些失败 tag 已删除；成功发布为 `v0.1.4`（首个）与 `v0.1.5`（登录鉴权），
  `latest` 指向最新成功 tag。

## 本地复现

```bash
# 只构建，不推送
docker buildx build --platform linux/amd64 -t zportico:local .

# 登录 ACR 后手动推送（一般不需要）
docker login crpi-d990qy21vgojj2m7.cn-heyuan.personal.cr.aliyuncs.com
docker tag zportico:local crpi-d990qy21vgojj2m7.cn-heyuan.personal.cr.aliyuncs.com/zyzs/zportico:manual
docker push crpi-d990qy21vgojj2m7.cn-heyuan.personal.cr.aliyuncs.com/zyzs/zportico:manual
```

## 常见失败

### `Log in to Aliyun ACR` 报 `unauthorized: authentication required`

说明 ACR 拒绝了 Secrets 里的用户名/密码，构建与推送还没开始。按顺序检查：

1. **Secret 类型**：必须放在 **Settings → Secrets and variables → Actions → Repository secrets**；
   放在 Environment secrets / Dependabot secrets 里，工作流默认读不到（账号为空同样会 401）。
2. **Secret 名称**：精确为 `ALIYUN_ACR_USERNAME`、`ALIYUN_ACR_PASSWORD`，不要有前后空格。
3. **用户名**：阿里云「容器镜像服务 → 个人实例 → 访问凭证」里显示的用户名（通常是阿里云账号或 RAM 用户），
   **不是**命名空间 `zyzs`，也不是 AccessKey ID。
4. **密码**：同一页面设置的 **Registry 登录密码**，不是阿里云登录密码，也不是 AccessKey Secret。
5. **权限**：RAM 用户需要该实例/命名空间的推送权限（如 `AliyunContainerRegistryFullAccess`）。
6. **网络**：使用公网地址；如果 ACR 开了 VPC/私有端点或 IP 白名单，GitHub 托管 runner 连不上。

本地先验证同一组凭证：

```bash
echo "$ACR_PASSWORD" | docker login crpi-d990qy21vgojj2m7.cn-heyuan.personal.cr.aliyuncs.com \
  -u "$ACR_USERNAME" --password-stdin
```

成功后再更新 GitHub Secrets，然后到 Actions 打开失败的 run → **Re-run all jobs**；
或者重新打一个 tag（例如 `v0.1.1`）触发。登录失败不会产生任何镜像，也不会占用 `latest`。
