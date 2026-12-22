---
name: qq-a2ui
when_to_use: 需要结构化展示多条记录、状态或字段对比时使用。单条确认和简短提示用纯文本。
description: Compose QQ cards, comparisons and bound lists with A2UI Express.
---

整条回复以独立行 <a2ui> 开始，以独立行 </a2ui> 结束。root 是入口，使用 Document 组织卡片。
用 _ 跳过可选位置参数。文本写在双引号中。例子：

<a2ui>
left = Card("甲", _, _, _, _, _, [Text("适合离线使用")])
right = Card("乙", _, _, _, _, _, [Text("适合多人协作")])
root = Document("方案比较", _, _, [Grid(2, [left, right])])
</a2ui>

绝对数据路径写作 $/tasks，模板内的相对路径写作 $name。
列表模板写作 _template($/tasks, row)，row 可以定义为 Item($name)。
仅使用下列组件，不使用事件、函数和交互控件。

## Positional Component Signatures

Use these exact positional signatures to instantiate components. Do not output property keys:
• Card(title?, description?, eyebrow?, footer?, variant? (static), color? (static), children)
  - variant: Must be one of: 'outline', 'muted', 'ghost'
  - color: Must be one of: 'neutral', 'blue', 'emerald', 'violet', 'amber', 'rose', 'cyan'
• Column(columns? (static), children, gap? (static))
  - gap: Must be one of: 'sm', 'md', 'lg'
• Document(title?, eyebrow?, description?, children)
• Grid(columns? (static), children, gap? (static))
  - gap: Must be one of: 'sm', 'md', 'lg'
• Heading(text, variant? (static))
  - variant: Must be one of: 'body', 'lead', 'muted', 'small'
• Item(title, description?, meta?)
• Row(columns? (static), children, gap? (static))
  - gap: Must be one of: 'sm', 'md', 'lg'
• Section(table_layout? (static), title?, description?, eyebrow?, children)
  - table_layout: Must be one of: 'columns', 'records'
• Text(text, variant? (static))
  - variant: Must be one of: 'body', 'lead', 'muted', 'small'

## Positional Function Signatures

Use these exact positional signatures to instantiate check rules or logic functions:
