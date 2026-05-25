FROM python:3.12-alpine

WORKDIR /app

# Alpine 装最小 build 工具用来编译 httpx 的可选 C 加速
RUN apk add --no-cache gcc musl-dev libffi-dev

# 装依赖
RUN pip install --no-cache-dir \
        "fastapi>=0.115" \
        "uvicorn[standard]>=0.32" \
        "httpx>=0.27" \
        "pydantic>=2.9" \
        "python-dotenv>=1.0"

# 拷贝应用代码（.env、data/ 通过 volume 挂载，不入镜像）
COPY app /app/app
COPY pyproject.toml /app/pyproject.toml

# /data 由 docker-compose 挂载持久卷
RUN mkdir -p /data

EXPOSE 9180

# 单进程，FastAPI 自带异步并发够用
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "9180"]
