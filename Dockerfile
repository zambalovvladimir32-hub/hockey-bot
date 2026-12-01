FROM python:3.11-slim

WORKDIR /app

# Обновляем систему и ставим системные библиотеки для браузера
RUN apt-get update && apt-get install -y wget gnupg libatomic1

# Жестко ставим нужные питон-библиотеки напрямую (без requirements.txt)
RUN pip install --no-cache-dir pyTelegramBotAPI==4.15.4 playwright==1.42.0

# Скачиваем браузер Chromium и все нужные ему зависимости
RUN playwright install chromium --with-deps

# Копируем нашего бота
COPY . .

# Запускаем бота
CMD ["python", "-u", "bot.py"]
