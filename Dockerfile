# Используем официальный образ Ubuntu, который на 100% совместим с Playwright
FROM ubuntu:22.04

WORKDIR /app

# Устанавливаем Python, pip и нужные системные пакеты
RUN apt-get update && apt-get install -y \
    python3.11 \
    python3-pip \
    wget \
    gnupg \
    libatomic1 \
    && rm -rf /var/lib/apt/lists/*

# Создаем симлинк, чтобы команда python работала
RUN ln -s /usr/bin/python3.11 /usr/bin/python

# Ставим питон-библиотеки
RUN pip install --no-cache-dir pyTelegramBotAPI==4.15.4 playwright==1.42.0

# Ставим браузер. Флаг --with-deps установит зависимости, 
# а если какого-то мелкого шрифта не будет — он это проигнорирует и пойдет дальше.
RUN playwright install chromium --with-deps

COPY . .

CMD ["python", "-u", "bot.py"]
