# 中国行政区离线数据（内部分析定位用）

本目录存放「地形/粗糙度覆盖可视化」窗口使用的中国省级、地级市行政区边界数据，
用于把项目场址定位到省 / 地级市，并绘制全国位置示意小图（inset）。

- 数据来源：<https://geo.datav.aliyun.com/areas_v3/bound/>
- 下载 / 整理日期：2026-12-11
- 文件结构：
  - `country.json`：全国省级 feature（含省界、省名、adcode、center）
  - `provinces/<adcode>.json`：各省级行政区的地级市 / 区县 feature
  - `index.json`：省级清单与文件映射

## 使用边界

仅供内部分析定位参考。对外正式成果 / 截图请使用自然资源部标准地图服务，
并按规定标注审图号；DataV 数据不是带审图号的官方标准地图。

`100000_JD`（南海诸岛示意）没有市级文件，属正常情况。

## 重新抓取

需要更新数据时，在仓库根执行：

```powershell
python tools/fetch_china_admin_data.py
python tools/fetch_china_admin_data.py --out data/china_admin --force
```
