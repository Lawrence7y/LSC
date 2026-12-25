# LSC 产品官网

`website/` 是可独立托管的静态站点。直接打开 `index.html` 即可预览，也可以在仓库根目录启动本地服务。

```sh
npx --yes http-server@14.1.1 website -a 127.0.0.1 -p 4817 -c-1 -d false
```

浏览器访问 `http://127.0.0.1:4817/`。网站与桌面后端独立，演示使用项目内的录像，无需登录、访问直播平台或麦克风。托管时发布整个 `website/`，保留 `assets/` 的相对路径并开启 HTTP Range，确保可以按章节跳播。

原片约 160 MiB，超过普通 GitHub 仓库单文件 100 MiB 的限制，因此不入 Git 仓库（见 `.gitignore`）。线上官网通过 GitHub Pages 发布，原片直接指向 GitHub Releases 的既有链接（`v1.5.3/LSC-Four-Views-1080p60.mp4`，支持 HTTP Range 在线播放与下载），对应 `index.html` 中 `#original` 的 `data-file` 和错误提示里的下载链接。原片设置了 `preload="none"`，不会随首屏加载。

线上地址：<https://lawrence7y.github.io/LSC/>。仓库内 `.github/workflows/pages.yml` 会在 `website/**` 变更推送到 `main` 时自动把整个 `website/` 目录发布到 GitHub Pages（无需把 160 MiB 原片同步到 Pages）。

## 更新版本

1. 从 [GitHub Releases](https://github.com/Lawrence7y/LSC/releases) 的 Assets 复制正式安装包的实际链接和大小。同步更新 `index.html` 首屏、页尾两个 `.main-action`、版本链接及体积说明。不要从本地构建产物名推算下载链接。
2. 核对 [Microsoft Store](https://apps.microsoft.com/detail/9nqwm5kprwf1?hl=zh-CN&gl=CN) 商品 ID 和页面。商店版以商店实际版本为准。
3. 更新功能说明时可查 `README.md`、`CHANGELOG.md`、`PRIVACY.md` 和 `lsc-electron/src/i18n/`。修改中文后，检查字体子集以外的字符是否需要补齐，未覆盖的字符会使用系统字体。
4. 在桌面和手机宽度验证演示短片、四轨对齐与还原、切片起止点、截图缩放、FAQ、下载链接与减少动态效果设置。

## 素材

- `assets/LSC-Four-Views-1080p60.mp4`（仅本地保留、不入库）是 `宣传物料/LSC-2026软件宣传片/LSC-四路视角-高清版.mp4` 的原样副本，1920×1080、60 fps、45.47 秒，含原 AAC 音轨。对应的 GitHub 发布原件是 `promo-video/gh-publish/LSC-Four-Views-1080p60.mp4`。页面中的六个章节时间均指向同一文件。
- `assets/round21/0.mp4` 至 `3.mp4` 来自 `promo-video/white/out/` 的 `VCT_R21`、`DANK1NG_R21`、`Kryst4l_R21` 和 `TheShy_R21`。波形来自每路真实音频的均方根。首次进入预览区自动静音播放，开启减少动态效果时改为手动播放。为展示同步前后差异，网页按 `promo-video/white/export.py` 的 0、21、28、32 帧还原延迟。点击对齐即可让四段录像使用同一播放时间。
- 计分板画面来自 `promo-video/white/hd/main60.mp4`，边界使用 `promo-video/white/detected.json` 的结果。工作台截图来自 `promo-video/white/listed.png` 和 `docs/images/lsc-v3-*`。网页演示不在本地运行 OCR，也不写入真实剪映草稿。公开推广前请核对赛事、主播、配乐等素材的使用许可。
- 首屏使用合成的山景播放器插画。各层原照片的 Unsplash 地址和页面截图出处记录在对应的 `.webp.json` 中。首屏仅作示意，以「界面预览」为应用实机界面。
- `assets/lsc-sc.woff2` 为 [Noto Sans SC](https://github.com/google/fonts/tree/main/ofl/notosanssc) 可变字体子集，许可见 `assets/OFL.txt`。
- `assets/brands.js` 取自 [Simple Icons v15](https://github.com/simple-icons/simple-icons/tree/15.0.0) 的 SVG 路径，平台商标归各自权利人所有。LSC 场记板延续项目原图形，部件动画在 `icons.js`、`motion.css` 与 `icon-effects.css` 中维护。
