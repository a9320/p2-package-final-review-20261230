# CHUNKS_MANIFEST · givegpt.rar · base64 分块（12 块）

**目标文件**：`givegpt.rar`，71351 字节，SHA-256 `7fe6f77507929c714f6308cebfa3161b3af22053402bb39d45c905453194614b`。
**拼法**：按 part01 → part12 顺序，把每个 `chunks/partNN.txt` 的全部文本原样（无换行、无空白）依次拼接，
得到 95136 个字符的 base64 串；`base64.b64decode(...)` 后应为 71351 字节且 sha256 一致。
每块长度是 4 的倍数，可单独解码。

| 块 | 字符数 | 文本 sha256 | 解码字节数 | 解码后 sha256 |
|---|---|---|---|---|
| `part01.txt` | 8000 | `127f6fd908fbadf0c4ef5ce0accf6496b6700669453bc45fa8a9fb4618882102` | 6000 | `2e52a4f71be3428f30426266424c1440bbfadc7e455f51a795114bbbaf8f1eb6` |
| `part02.txt` | 8000 | `591a367632661fa6c7e45f1ceec607a909c119675c412d45c5b9be4231f54cdf` | 6000 | `92207caa69046925240bb181935d8a52ea72588cd9f7e972ef84b12292dfb7f9` |
| `part03.txt` | 8000 | `4760a4ee467862167a0cd419a8d78c67923f2792456fc00c2d888e275bd3d95b` | 6000 | `f7e83e8aa75c39537e79bd70062b72ad35dd7773b250ec55b36224c8ddfc2cb6` |
| `part04.txt` | 8000 | `a3641a86eec0feeebf461e0b0530bf9134a7f05773c582e7a40be836a2e3073f` | 6000 | `b6acf5a8167922e8628e6799fd86aa17cf7458479202338f628f678871d12391` |
| `part05.txt` | 8000 | `8a41bf7912a14721a4ce4041f06109bc67cf6986609cac525a4c1a7e3617ca62` | 6000 | `b851359350dca76ddbed0ffda5ff24c9e56502dcda6e8a0d099c9e2d0d3c504c` |
| `part06.txt` | 8000 | `5f6e2a90c03e22b3bcc8e4179a1836d469d3d945fbbf4c3f0699bcb2e4b9457e` | 6000 | `034b378cc7d3cdf913d83939f528ba1c7bb77c2f1f9f4722b76b72b4c1c8a4e9` |
| `part07.txt` | 8000 | `fc4dad5349281119410d58c80c94838af2231654886e484125510aec8ec340b5` | 6000 | `8880b1914298082f785ad82b34d997b9fb82ad454b55f542dc432255ac4aa2fd` |
| `part08.txt` | 8000 | `5e9dde94943666ce31b56ae77b468858912c5ac88c9769191b82bd87f8eff062` | 6000 | `fe1e056face54678d3d51e6a5fee2d02096f03521e2e4fc181bad7e08cf09535` |
| `part09.txt` | 8000 | `ce7daabef26d8b1ea7b9dcb502c9864046f81bfed69e4f8058749615ccda45dc` | 6000 | `2abe29647538900df349d8c4366d8887408452addd392bba258b7ed4a1523407` |
| `part10.txt` | 8000 | `30664c40ebac3b63616eb144bdf9d6dfbf25fd179ab09476861097966d7e1d1d` | 6000 | `a3317b83b977b23c2fa6dbb46ee8b4f708b5aa8d6d0fc8bf9f3b27a0a83bf8f2` |
| `part11.txt` | 8000 | `655050f5f569f214c455cba20f4b9625922cd88e7184f129a3291bff3c0043d6` | 6000 | `d47af84602bff7cafbabd992c701aa7e98a65030d0f24fe3d8f2d76ba15342bc` |
| `part12.txt` | 7136 | `db95e57fb1075749db25078efbcda0f76aba28c1869f4c87c7c5b2f0380ca47e` | 5351 | `e28f09632022dccb3721c6ac315e416c75277812964e47ca4b92d6ea4c08e333` |

## 机器可读清单（JSON；顺序即拼接顺序）

```json
[{"part": "part01.txt", "chars": 8000, "text_sha256": "127f6fd908fbadf0c4ef5ce0accf6496b6700669453bc45fa8a9fb4618882102", "decoded_bytes": 6000, "decoded_sha256": "2e52a4f71be3428f30426266424c1440bbfadc7e455f51a795114bbbaf8f1eb6"}, {"part": "part02.txt", "chars": 8000, "text_sha256": "591a367632661fa6c7e45f1ceec607a909c119675c412d45c5b9be4231f54cdf", "decoded_bytes": 6000, "decoded_sha256": "92207caa69046925240bb181935d8a52ea72588cd9f7e972ef84b12292dfb7f9"}, {"part": "part03.txt", "chars": 8000, "text_sha256": "4760a4ee467862167a0cd419a8d78c67923f2792456fc00c2d888e275bd3d95b", "decoded_bytes": 6000, "decoded_sha256": "f7e83e8aa75c39537e79bd70062b72ad35dd7773b250ec55b36224c8ddfc2cb6"}, {"part": "part04.txt", "chars": 8000, "text_sha256": "a3641a86eec0feeebf461e0b0530bf9134a7f05773c582e7a40be836a2e3073f", "decoded_bytes": 6000, "decoded_sha256": "b6acf5a8167922e8628e6799fd86aa17cf7458479202338f628f678871d12391"}, {"part": "part05.txt", "chars": 8000, "text_sha256": "8a41bf7912a14721a4ce4041f06109bc67cf6986609cac525a4c1a7e3617ca62", "decoded_bytes": 6000, "decoded_sha256": "b851359350dca76ddbed0ffda5ff24c9e56502dcda6e8a0d099c9e2d0d3c504c"}, {"part": "part06.txt", "chars": 8000, "text_sha256": "5f6e2a90c03e22b3bcc8e4179a1836d469d3d945fbbf4c3f0699bcb2e4b9457e", "decoded_bytes": 6000, "decoded_sha256": "034b378cc7d3cdf913d83939f528ba1c7bb77c2f1f9f4722b76b72b4c1c8a4e9"}, {"part": "part07.txt", "chars": 8000, "text_sha256": "fc4dad5349281119410d58c80c94838af2231654886e484125510aec8ec340b5", "decoded_bytes": 6000, "decoded_sha256": "8880b1914298082f785ad82b34d997b9fb82ad454b55f542dc432255ac4aa2fd"}, {"part": "part08.txt", "chars": 8000, "text_sha256": "5e9dde94943666ce31b56ae77b468858912c5ac88c9769191b82bd87f8eff062", "decoded_bytes": 6000, "decoded_sha256": "fe1e056face54678d3d51e6a5fee2d02096f03521e2e4fc181bad7e08cf09535"}, {"part": "part09.txt", "chars": 8000, "text_sha256": "ce7daabef26d8b1ea7b9dcb502c9864046f81bfed69e4f8058749615ccda45dc", "decoded_bytes": 6000, "decoded_sha256": "2abe29647538900df349d8c4366d8887408452addd392bba258b7ed4a1523407"}, {"part": "part10.txt", "chars": 8000, "text_sha256": "30664c40ebac3b63616eb144bdf9d6dfbf25fd179ab09476861097966d7e1d1d", "decoded_bytes": 6000, "decoded_sha256": "a3317b83b977b23c2fa6dbb46ee8b4f708b5aa8d6d0fc8bf9f3b27a0a83bf8f2"}, {"part": "part11.txt", "chars": 8000, "text_sha256": "655050f5f569f214c455cba20f4b9625922cd88e7184f129a3291bff3c0043d6", "decoded_bytes": 6000, "decoded_sha256": "d47af84602bff7cafbabd992c701aa7e98a65030d0f24fe3d8f2d76ba15342bc"}, {"part": "part12.txt", "chars": 7136, "text_sha256": "db95e57fb1075749db25078efbcda0f76aba28c1869f4c87c7c5b2f0380ca47e", "decoded_bytes": 5351, "decoded_sha256": "e28f09632022dccb3721c6ac315e416c75277812964e47ca4b92d6ea4c08e333"}]
```

