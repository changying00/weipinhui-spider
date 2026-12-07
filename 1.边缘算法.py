import ddddocr

# 初始化滑块检测对象
slide = ddddocr.DdddOcr(det=False, ocr=False)

# 读取滑块图和背景图
with open('target.png', 'rb') as f:
    target_bytes = f.read()

with open('background.png', 'rb') as f:
    background_bytes = f.read()

# 匹配位置
res = slide.slide_match(target_bytes, background_bytes)
print(f"滑块位置: {res}")

# 可视化结果
# background = cv2.imdecode(np.frombuffer(background_bytes, np.uint8), cv2.IMREAD_COLOR)
x1, y1, x2, y2 = res["target"]

# # 在背景图上绘制匹配位置
# cv2.rectangle(background, (x1, y1), (x2, y2), (0, 255, 0), 2)

# # 显示结果
# plt.figure(figsize=(10, 6))
# plt.imshow(cv2.cvtColor(background, cv2.COLOR_BGR2RGB))
# plt.title("滑块匹配结果")
# plt.axis('off')
# plt.savefig("slide_result.jpg")
# plt.show()