# Use the Slurm base image
FROM ghcr.io/watonomous/slurm-dist:v0.0.12-daemon-base

# Install Python and any dependencies
RUN apt-get update && apt-get install -y --no-install-recommends python3 python3-pip \
    && rm -rf /var/lib/apt/lists/*

# Set the working directory in the container
WORKDIR /home/watcloud-slurm-ci/

# Install Python requirements before copying code so code edits reuse this layer
COPY requirements.txt /home/watcloud-slurm-ci/
RUN pip3 install --no-cache-dir -r requirements.txt

# Every module, so that a new one cannot be left out and crash the pod at import
COPY *.py allocation_scripts/apptainer.sh start.sh /home/watcloud-slurm-ci/
RUN chmod +x *.sh

# Create watcloud-slurm-ci user with UID 1814 within the container
RUN useradd -u 1814 -m -d /home/watcloud-slurm-ci watcloud-slurm-ci
RUN chown -R watcloud-slurm-ci:watcloud-slurm-ci /home/watcloud-slurm-ci/

# Run the Python script and start Slurm munge daemon via supervisord
# Note the env variable GITHUB_ACCESS_TOKEN will need to be set
ENTRYPOINT ["/home/watcloud-slurm-ci/start.sh"]