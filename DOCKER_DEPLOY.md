# PandOCR Docker 部署指南

## 📦 项目架构

```
┌─────────────────────┐
│   用户浏览器         │
│  localhost:8000     │
└──────────┬──────────┘
           │
           ↓
┌─────────────────────┐
│  pandocr-web        │ ← 我们的前端服务
│  FastAPI + 静态页面  │   (端口 8000)
└──────────┬──────────┘
           │
           ↓
┌─────────────────────┐
│ paddleocr-vl-api    │ ← PaddleOCR-VL Pipeline
│  文档解析服务        │   (端口 8080)
└──────────┬──────────┘
           │
           ↓
┌─────────────────────┐
│ paddleocr-vlm-server│ ← VLLM 推理引擎
│  GPU 加速推理       │   (内部端口)
└─────────────────────┘
```

## 🚀 快速开始

### 1. 构建并启动所有服务

```bash
# 使用现有的 env.txt 文件
docker compose --env-file env.txt -f docker-compose.yml up -d --build
```

### 2. 查看服务状态

```bash
docker compose -f docker-compose.yml ps
```

预期输出：
```
NAME                   STATUS          PORTS
paddleocr-vlm-server   Up (healthy)    
paddleocr-vl-api       Up (healthy)    0.0.0.0:8080->8080/tcp
pandocr-web            Up (healthy)    0.0.0.0:8000->8000/tcp
```

### 3. 访问应用

- **前端界面**: http://localhost:8000
- **PaddleOCR API**: http://localhost:8080

### 4. 查看日志

```bash
# 查看所有服务日志
docker compose -f docker-compose.yml logs -f

# 查看特定服务日志
docker compose -f docker-compose.yml logs -f pandocr-web
docker compose -f docker-compose.yml logs -f paddleocr-vl-api
docker compose -f docker-compose.yml logs -f paddleocr-vlm-server
```

### 5. 停止服务

```bash
# 停止但保留容器和数据
docker compose -f docker-compose.yml stop

# 停止并删除容器（保留镜像和数据卷）
docker compose -f docker-compose.yml down

# 完全清理（包括数据卷）
docker compose -f docker-compose.yml down -v
```

## 🔧 配置说明

### 环境变量 (env.txt)

```bash
API_IMAGE_TAG_SUFFIX=latest-offline      # PaddleOCR API 镜像标签
VLM_BACKEND=vllm                         # VLM 后端类型
VLM_IMAGE_TAG_SUFFIX=latest-offline      # VLM 镜像标签
```

### 数据持久化

- **OCR 提取的图片**: 存储在 Docker 卷 `ocr_images`
  ```bash
  # 查看卷位置
  docker volume inspect pandocr_ocr_images
  
  # 备份数据
  docker run --rm -v pandocr_ocr_images:/data -v $(pwd):/backup \
    alpine tar czf /backup/ocr_images_backup.tar.gz -C /data .
  ```

- **解析任务**：`ocr_data` 卷保存 SQLite、原始 PDF/图片、已解析页面和提取图片。重启或重建 WebUI 时保留该数据卷。执行 `docker compose -f docker-compose.yml down -v` 会删除任务数据。
- **运行时镜像方式**：重新构建 `paddleocr-vl-runtime` 镜像以安装新版依赖，并确保 `/workspace` 中的新代码完整挂载。将 `OCR_DATA_DIR` 设置为容器可写且持久化的目录（例如挂载到 `/data/ocr`）。

### 独立 WebUI 的离线部署

已有可访问的 PaddleOCR API 时，可以提前在联网且架构一致的环境构建 WebUI 运行时，将镜像和项目源码传到目标服务器。

```bash
docker build -t pandocr-runtime:latest paddleocr-vl-runtime
docker save -o pandocr-runtime.tar pandocr-runtime:latest
```

在目标服务器加载镜像，进入项目源码目录，并根据实际部署设置 OCR API 的地址和 Docker 网络。

```bash
docker load -i pandocr-runtime.tar
OCR_NETWORK=your-ocr-network
PADDLE_URL=http://paddleocr-vl-api:8080/layout-parsing
docker run -d --pull never --name pandocr-web --restart unless-stopped \
  --network "$OCR_NETWORK" -p 8000:8000 \
  -e PADDLE_SERVICE_URL="$PADDLE_URL" -e OCR_DATA_DIR=/data/ocr \
  -v "$PWD:/workspace" -v pandocr_ocr_data:/data/ocr \
  pandocr-runtime:latest
```

运行时镜像包含 Python 依赖和 Markdown 预览资源。任务队列及解析结果存储在持久化卷中。

### 端口配置

如果需要修改端口，编辑 `docker-compose.yml`：

```yaml
services:
  pandocr-web:
    ports:
      - "8000:8000"  # 改为 "你的端口:8000"
```

## 🛠️ 高级操作

### 仅重新构建前端服务

```bash
docker compose --env-file env.txt -f docker-compose.yml up -d --no-deps --build pandocr-web
```

### 更新镜像

```bash
# 拉取最新的 PaddleOCR-VL 镜像
docker compose -f docker-compose.yml pull paddleocr-vl-api paddleocr-vlm-server

# 重新启动
docker compose -f docker-compose.yml up -d
```

### 资源限制

如果需要限制资源使用，在 `docker-compose.yml` 中添加：

```yaml
services:
  pandocr-web:
    deploy:
      resources:
        limits:
          cpus: '2'
          memory: 2G
        reservations:
          cpus: '1'
          memory: 1G
```

## 🐛 故障排查

### 1. 前端无法连接到后端

检查网络连接：
```bash
docker compose -f docker-compose.yml exec pandocr-web curl http://paddleocr-vl-api:8080/health
```

### 2. GPU 不可用

检查 NVIDIA 驱动和 Docker GPU 支持：
```bash
nvidia-smi
docker run --rm --gpus all nvidia/cuda:12.6.0-base-ubuntu22.04 nvidia-smi
```

### 3. 服务启动失败

查看详细日志：
```bash
docker compose -f docker-compose.yml logs --tail=100 [服务名]
```

### 4. 健康检查失败

手动测试健康检查端点：
```bash
curl http://localhost:8000/
curl http://localhost:8080/health
```

## 📊 监控和维护

### 查看资源使用

```bash
docker stats
```

### 清理未使用的资源

```bash
# 清理未使用的镜像
docker image prune -a

# 清理未使用的容器
docker container prune

# 清理未使用的卷
docker volume prune
```

## 🔒 生产环境建议

1. **使用具体的镜像版本标签**（而不是 `latest`）
2. **配置反向代理**（如 Nginx）处理 HTTPS
3. **设置资源限制**防止资源耗尽
4. **配置日志轮转**防止磁盘占满
5. **定期备份数据卷**
6. **使用环境变量管理敏感配置**

### Nginx 反向代理示例

```nginx
server {
    listen 80;
    server_name your-domain.com;

    location / {
        proxy_pass http://localhost:8000;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        
        # 大文件上传支持
        client_max_body_size 100M;
        proxy_read_timeout 300s;
        proxy_connect_timeout 75s;
    }
}
```

## 📝 开发模式

如果需要在开发时实时更新代码：

```yaml
services:
  pandocr-web:
    volumes:
      - ./server.py:/app/server.py
      - ./static:/app/static
    command: uvicorn server:app --host 0.0.0.0 --port 8000 --reload
```

然后运行：
```bash
docker compose -f docker-compose.yml up -d pandocr-web
```

## 🎉 完成！

现在你的 PandOCR 应用已经完全容器化，可以轻松部署到任何支持 Docker 的环境！

