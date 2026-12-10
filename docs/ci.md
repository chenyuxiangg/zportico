# CI：打 tag 自动构建并推送 ACR

仓库使用 GitHub Actions。每次向 GitHub **推送 tag**（任何 tag）都会触发
[`.github/workflows/release-image.yml`](../.github/workflows/release-image.yml)：

1. checkout tag 对应的提交；
2. 用 Buildx 构建 `linux/amd64` 镜像（与 `Dockerfile` / `docker-compose.yml` 相同）；
3. 推送到阿里云 ACR：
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

## 工作流细节

- 运行环境：`ubuntu-24.04` + `docker/setup-buildx-action`；
- 平台：仅 `linux/amd64`（与当前 bubblewrap / 镜像验证环境一致）；
- 缓存：`type=gha`，重复构建会复用 npm/pip 层；
- `provenance: false`：ACR 个人版对 attestation manifest 支持不一，保持单 manifest；
- 构建失败（源码、npm/pip、登录、推送）都会让工作流红灯，不会产生半成品 tag。

## 本地复现

```bash
# 只构建，不推送
docker buildx build --platform linux/amd64 -t zportico:local .

# 登录 ACR 后手动推送（一般不需要）
docker login crpi-d990qy21vgojj2m7.cn-heyuan.personal.cr.aliyuncs.com
docker tag zportico:local crpi-d990qy21vgojj2m7.cn-heyuan.personal.cr.aliyuncs.com/zyzs/zportico:manual
docker push crpi-d990qy21vgojj2m7.cn-heyuan.personal.cr.aliyuncs.com/zyzs/zportico:manual
```
