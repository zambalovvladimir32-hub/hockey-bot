FROM ubuntu:22.04

WORKDIR /app

# Отключаем интерактивные запросы системы
ENV DEBIAN_FRONTEND=noninteractive

# Ставим родной Python 3 (3.10) и системные пакеты
RUN apt-get update && apt-get install -y \
    python3 \
    python3-pip \
    wget \
    gnupg \
    libatomic1 \
    && rm -rf /var/lib/apt/lists/*

# Ставим библиотеки именно через pip3
RUN pip3 install --no-cache-dir pyTelegramBotAPI==4.15.4 playwright==1.42.0

# Устанавливаем зависимости браузера
RUN playwright install chromium --with-deps

COPY . .

# Запускаем бота через системный python3
CMD ["python3", "-u", "bot.py"]
