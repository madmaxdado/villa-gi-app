FROM python:3.13-alpine
RUN apk add --no-cache tzdata
COPY copia.py main.py /app/
WORKDIR /app
CMD ["python", "-u", "main.py"]
