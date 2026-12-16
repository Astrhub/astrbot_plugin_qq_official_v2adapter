<!-- 来源: https://bot.q.qq.com/wiki/develop/api-v2/autogen/api/v2_groups_group_openid_announces.get.html · 抓取 2026-12-17 -->

# 查询群公告列表

分页查询群公告列表。

## 请求

### 基础信息

| 字段 | 值 |
| --- | --- |
| HTTP URL | /v2/groups/{group_openid}/announces |
| HTTP Method | GET |
| 接口频率限制 | 30 QPS |

## 路径参数

| 名称 | 类型 | 必填 | 描述 |
| --- | --- | --- | --- |
| group_openid | string | 是 | 群OpenID |

## 请求体

| 名称 | 类型 | 必填 | 描述 |
| --- | --- | --- | --- |
| cursor | string | 否 | 分页游标，首页传空 |
| limit | integer | 否 | 单页数量，默认 10，最大 50 |

### 请求示例

**查询群公告列表**

```text
GET /v2/groups/3E5D8A1F7B2C9E4D6A0F1B3C5D7E9F2A/announces?cursor=&limit=10
```

## 响应

### 响应体

| 名称 | 类型 | 描述 |
| --- | --- | --- |
| announces | [][GroupAnnouncement](#groupannouncement) | 公告与入群须知合并列表，按时间倒序；入群须知仅在首页出现且排在最前 |
| next_cursor | string | 下一页游标，空表示没有更多 |

#### GroupAnnouncement

| 名称 | 类型 | 描述 |
| --- | --- | --- |
| content | string | 内容 |
| publish_time | string | 发布时间（RFC3339 格式） |
| pinned | boolean | 是否置顶（入群须知恒为 false） |
| publisher_openid | string | 发布人 openid |
| publisher_name | string | 发布人昵称 |
| read_count | integer | 已读人数（入群须知恒为 0） |
| images | []string | 图片 URL 列表 |
| type | string | 类型：announcement-公告 / instruction-入群须知 |

## 响应示例

```json
{
  "announces": [
    {
      "content": "入群须知测试",
      "publish_time": "2026-12-03T16:20:34+08:00",
      "pinned": false,
      "publisher_openid": "B5D2C8A1E4F6A2C8D0E2F4A6B8C0D2E4",
      "publisher_name": "abcdef",
      "read_count": 0,
      "images": [],
      "type": "instruction"
    },
    {
      "content": "公告测试",
      "publish_time": "2026-12-03T16:31:08+08:00",
      "pinned": true,
      "publisher_openid": "B5D2C8A1E4F6A2C8D0E2F4A6B8C0D2E4",
      "publisher_name": "xxx",
      "read_count": 2,
      "images": [
        "https://gdynamic.qpic.cn/gdynamic/fPbP01GTfeHw2iaJTNckH61SxZ3wMHCSKERzS5LjGRGw/628"
      ],
      "type": "announcement"
    }
  ],
  "next_cursor": ""
}
```

### 错误码

| 错误码 | 描述 | 排查建议 |
| --- | --- | --- |
| 11253 | 应用无接口访问权限 | 该接口仅白名单机器人可用，请联系平台运营申请权限 |
