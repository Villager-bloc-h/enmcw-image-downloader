# Minecraft Wiki 图片下载器

下载 [minecraft.wiki](https://minecraft.wiki) 上任意页面、分类或文件页里的图片。

![Python](https://img.shields.io/badge/python-3.9%2B-blue)
![License](https://img.shields.io/badge/license-MIT-green)

## 安装

```bash
git clone https://github.com/Villager-bloc-h/enmcw-image-downloader.git
cd enmcw-image-downloader
pip install -r requirements.txt
```

## 使用

```bash
python wiki_image_downloader.py                                  # 交互模式
python wiki_image_downloader.py Creeper                          # 条目页
python wiki_image_downloader.py "Category:Marketplace_buttons"   # 分类
python wiki_image_downloader.py "https://minecraft.wiki/w/Diamond" -o diamond
```

不带参数运行会提示输入页面名（Windows 下也可以直接双击 `run.bat`）：

```
页面名称 > Creeper
页面名称 > Category:Marketplace_buttons
页面名称 >
```

输入后回车开始下载，空行退出。下载结果保存在脚本旁边的 `images\<页面名>\` 目录。

如果双击 `.py` 文件打开的是编辑器，说明系统没有把 `.py` 关联到 Python，改用 `run.bat` 即可。

常用参数：

| 参数 | 说明 |
| --- | --- |
| `-o, --out` | 输出目录（默认 `images/<页面名>`） |
| `-w, --workers` | 并发线程数（默认 4） |
| `-n, --limit` | 每个目标只下前 N 张 |
| `--dry-run` | 只列出 URL，不下载 |
| `--thumb-width` | 下载指定宽度的缩略图 |
| `--overwrite` | 覆盖已存在的文件 |
| `--no-sha1` | 跳过 sha1 校验 |

其余参数见 `python wiki_image_downloader.py --help`。

## 输出

```
images/
└── Creeper/
    ├── Creeper JE2.png
    └── manifest.json
```

`manifest.json` 记录每个文件的来源 URL、尺寸、sha1 和状态。

## 说明

- 自动识别页面 / 分类 / 文件页，标题和 URL 都能输入
- 图片与源站 sha1 一致；已下载的文件自动跳过，支持断点续传
- minecraft.wiki 前有 Cloudflare Polish，直接请求会拿到重压缩的副本；脚本给 URL 加随机参数绕过边缘缓存，取回原始文件
- 请控制请求频率并遵守站点使用条款

## License

[MIT](LICENSE)
