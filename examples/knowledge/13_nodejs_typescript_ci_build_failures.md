# [CI-NODE-01] Node.js / TypeScript CI 锁文件冲突、Heap OOM 与构建失败排障手册

当 Node.js / TypeScript 前端或全栈工程在 CI 报 `npm ci` 锁校验失败、TypeScript `TS23xx` 编译中断或 Webpack / Vite 打包阶段 `JavaScript heap out of memory` 时，按环境锁一致性、大小写敏感路径与 V8 堆限制三步定位。

## 一、依赖安装与跨平台路径陷阱

1. **`npm ERR! `npm ci` can only install packages when your package.json and package-lock.json are in sync`（或 `ERR_PNPM_OUTDATED_LOCKFILE`）**：
   - 原因：开发提交修改了 `package.json` 版本范围但未同步更新锁文件，或本地 Node/npm 大版本（如 npm 10 vs CI npm 9）生成的 lockfileVersion 结构不一致。
   - **修复方案**：CI 严禁改用 `npm install` 绕过校验（会导致线上构建产物不可复现），应在本地相同包管理器版本下重新生成锁文件并提交，同时通过 `.nvmrc` 或 `package.json` 的 `"packageManager"` + `corepack enable` 固定版本。
2. **本地 macOS / Windows 编译通过，Linux CI 报 `Cannot find module './Components/Header'`（`TS2307` / `Module not found`）**：
   - **经典跨系统故障**：macOS（APFS 默认）与 Windows（NTFS）文件系统**大小写不敏感**，而 Linux CI 容器（ext4 / overlay2）**严格区分大小写**；当磁盘真实文件名为 `components/Header.tsx` 而代码写了 `./Components/Header` 或 Git 曾改名但未触发 `git mv` 时，Linux CI 必挂。
   - **修复方案**：在 `tsconfig.json` 强制开启 `"forceConsistentCasingInFileNames": true`，并用 `git mv` 修正仓库树中的真实文件名大小写。

## 二、打包阶段 V8 内存溢出与 Native 模块错误

1. **`FATAL ERROR: Ineffective mark-compacts near heap limit Allocation failed - JavaScript heap out of memory`**：
   - V8 默认老生代堆上限在容器环境约 1.5GB～2GB，大型 TypeScript 全量类型检查 + SourceMap 生成极易触顶。
   - **修复方案**：在 CI 打包步骤配置 `NODE_OPTIONS="--max-old-space-size=4096"`（确保 Runner 内存充足），关闭生产不对外暴露的庞大内联 SourceMap 或拆分 `tsc --noEmit` 与 `vite build` 独立进程执行。
