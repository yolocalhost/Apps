# Extra trusted root CAs (optional)

If this machine reaches the internet through a TLS-inspecting proxy (common in
corporate networks), the Docker build cannot verify PyPI's certificate. Drop the
proxy's root CA bundle here as one or more `.pem` / `.crt` files and rebuild:

```bash
cp /path/to/proxy-ca.pem certs/
docker compose build
```

The Dockerfile installs any certificate in this directory into the image's trust
store. Certificate files are git-ignored; only this README is committed.
