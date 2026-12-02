FROM ubuntu:22.04

WORKDIR /app

ENV DEBIAN_FRONTEND=noninteractive

RUN apt-get update && apt-get install -y \
    python3 \
    python3-pip \
    wget \
    gnupg \
    libatomic1 \
    && rm -rf /var/lib/apt/lists/*

# Жестко ставим все 3 нужные библиотеки, включая Firebase
RUN pip3 install --no-cache-dir pyTelegramBotAPI playwright firebase-admin==6.5.0

RUN playwright install chromium --with-deps

COPY . .

CMD ["python3", "-u", "bot.py"]
