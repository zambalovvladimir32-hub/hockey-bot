FROM python:3.11-slim

WORKDIR /app

# Обновляем систему и ставим критически важную libatomic1
RUN apt-get update && apt-get install -y wget gnupg libatomic1

# Ставим библиотеки Python
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Скачиваем браузер Chromium и все нужные ему зависимости
RUN playwright install chromium --with-deps

# Копируем нашего бота
COPY . .

# Запускаем бота
CMD ["python", "-u", "bot.py"]
