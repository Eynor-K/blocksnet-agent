# Регистрация BlocksNet в CodeSynapse

Для A2A укажите публичный адрес сервиса в `endpoint_url` и корневой JSON-RPC путь:

```json
{
  "name": "blocksnet_urban",
  "endpoint_url": "https://<host>",
  "rpc_endpoint": "/",
  "request_timeout_seconds": 300,
  "enabled": true,
  "auth": { "type": "none" }
}
```

Карточка агента доступна по `/.well-known/agent-card.json`. Расширение входных данных городской задачи: `https://blocksnet.itmo.ru/extensions/urban-task-input/v1`.

Настройки авторизации зависят от развёртывания; секреты передаются через конфигурацию окружения и не включаются в эту инструкцию. MCP-сервер можно подключить отдельно для вызова отдельных инструментов.
