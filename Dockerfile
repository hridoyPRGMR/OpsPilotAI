# Multi-stage build for OpsPilotAI
# Stage 1: restore & publish (SDK image — large, not shipped)
# Stage 2: runtime (ASP.NET runtime image — minimal, what gets deployed)

# ── Build stage ────────────────────────────────────────────────────────────────
FROM mcr.microsoft.com/dotnet/sdk:10.0 AS build
WORKDIR /src

# Copy project file first and restore separately so NuGet layers are cached
# even when only source files change.
COPY OpsPilotAI.csproj ./
RUN dotnet restore OpsPilotAI.csproj --locked-mode

# Copy source and publish a trimmed, release build
COPY . .
RUN dotnet publish OpsPilotAI.csproj \
    --configuration Release \
    --no-restore \
    --output /app/publish

# ── Runtime stage ──────────────────────────────────────────────────────────────
FROM mcr.microsoft.com/dotnet/aspnet:10.0 AS runtime
WORKDIR /app

# curl is used by the docker-compose healthcheck; the base image does not include it.
RUN apt-get update \
    && apt-get install -y --no-install-recommends curl \
    && rm -rf /var/lib/apt/lists/*

# Run as non-root. .NET 8+ images ship a built-in "app" user (UID in $APP_UID);
# the Ubuntu-based .NET 10 image has no addgroup/adduser.
# Logs (audit, feedback, application) go to /app/logs; saved questions and boards to /app/data.
RUN mkdir -p /app/logs /app/data && chown $APP_UID /app/logs /app/data
USER $APP_UID

COPY --from=build /app/publish .

# Kestrel default port — overridden by ASPNETCORE_URLS or docker-compose ports mapping
EXPOSE 8080

ENV ASPNETCORE_URLS=http://+:8080

ENTRYPOINT ["dotnet", "OpsPilotAI.dll"]
