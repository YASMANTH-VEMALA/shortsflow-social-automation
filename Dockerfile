# Use an official Python 3.10 slim runtime as a parent image
FROM python:3.10-slim

# Set environment variables for production execution
ENV PYTHONUNBUFFERED=1 \
    DEBIAN_FRONTEND=noninteractive \
    PORT=8000 \
    HOST=0.0.0.0

# Set work directory in the container
WORKDIR /app

# Install system dependencies (ffmpeg is required for video cropping, libgl/glib for OpenCV)
RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg \
    libgl1 \
    libglib2.0-0 \
    libsm6 \
    libxext6 \
    libxrender1 \
    git \
    && rm -rf /var/lib/apt/lists/*

# Copy python dependencies file first to leverage Docker cache
COPY requirements.txt /app/

# Install python dependencies
RUN pip install --no-cache-dir -r requirements.txt

# Copy all project files into the container
COPY . /app/

# Create empty output directory inside container for generated clips
RUN mkdir -p /app/output

# Expose port 8000 for cloud runtime mapping
EXPOSE 8000

# Start server using the standard python app.py entry point
CMD ["python", "app.py"]
