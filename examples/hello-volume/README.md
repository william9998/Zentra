# hello-volume

有硬碟的 Application 範例：計數存在 `/data/counter.db`（SQLite），重啟、換版、回滾之後接著數。

```bash
docker build -t localhost:6000/apps/hello-volume:1 examples/hello-volume
docker push localhost:6000/apps/hello-volume:1
zentra apps create hello-volume --type api
echo '{"health_path": "/healthz", "volume": {"size": "1Gi"}}' | zentra deploy hello-volume localhost:6000/apps/hello-volume:1 --spec -
curl http://hello-volume.apps.localhost:18080/      # {"count": 1, ...}，每打一次 +1
```

- `POST /fill?mb=N` 寫一個 N MB 的檔、`POST /clear` 刪掉，用來看 Console 上的硬碟用量（每 5 分鐘量一次）。
- 規則見 `specs/application.md`〈硬碟〉：只能跑 1 份、換版先停舊的（中斷幾秒）、硬碟不能從 spec 拿掉。
