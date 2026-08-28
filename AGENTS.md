# 项目协作约定

## 海外服务器

- SSH 别名：`kidbook-global`
- 主机：`43.157.42.32`（用户 `ubuntu`，端口 `22`）
- 服务器项目目录：`/home/ubuntu/wzh-wr/KidBookAI`
- 本机私钥：`%USERPROFILE%\\.ssh\\kidbookai_43_157_42_32`
- 已配置公钥免密登录；不得在仓库中保存私钥、密码或其他凭据。

涉及该服务器的登录、上传或部署操作时，优先给出可在本机 PowerShell 直接执行的命令，并使用 `ssh kidbook-global`、`scp` 或 `rsync`（若本机可用）。执行可能覆盖生产文件的上传命令前，先明确目标路径和覆盖范围。
