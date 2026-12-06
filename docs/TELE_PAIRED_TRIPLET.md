# O mesmo disparo triplo nas rotas RAW e JPEG

Em 28/11/2026 cruzamos os três primeiros DNGs da sequência estática de cinco com os três JPEGs que o HAL entregou nos mesmos instantes. O comparador verifica a sessão, os timestamps e a ordem do burst, confere os três hashes de entrada contra o relatório de instrumentação e verifica o hash do arquivo final. O quinto RAW permanece reservado para o [teste de fusão por prefixos](TELE_BURST_QUALITY.md).

O Galaxy S24 reprocessou os três JPEGs privados pelo worker da Foto automática com Real-ESRGAN. A instrumentação confirmou três entradas aceitas e uma única publicação, copiou a fotografia para a bancada e removeu somente a linha de teste. A tele capturou as fontes a 3×. O replay foi configurado para 30× com o crop residual 10,346219 medido anteriormente. O recorte original foi de 353 × 264 e o JPEG final de 1412 × 1056.

No host, os três DNGs correspondentes passaram pelo alinhamento Bayer, fusão com rejeição de movimento, GainMaps, MHC e matriz de cor da âncora. O recorte segue o mesmo arredondamento e orientação do aplicativo. O resultado foi salvo em PNG sem perda e em JPEG sRGB de laboratório com qualidade 96 e amostragem 4:4:4. O JPEG do aplicativo foi reduzido por área para comparar ambas as rotas no grid de 353 × 264. A análise usa o PNG antes da compressão de laboratório.

| Versão no grid nativo | MAD de alta frequência em áreas planas | Gradiente mediano nas bordas do JPEG | ΔE76 mediano vs. JPEG do aplicativo |
|---|---:|---:|---:|
| Três RAW, exposição de revelação 0 EV | 2,63 | 14,05 | 18,65 |
| Os mesmos três RAW, +1 EV | 3,53 | 18,85 | 6,00 |
| Worker com os três JPEGs correspondentes | 1,02–1,03 | 31,12–31,13 | referência prática |

A região comum cobriu 94,8% do recorte. No ensaio a 0 EV, os pontos de validação tiveram erro mediano de 0,46 pixel. O JPEG apresenta menos granulação no papel e maior contraste das letras. A revelação a +1 EV aproxima a luminosidade, mas conserva mais ruído e menor contraste nas bordas. O resultado apresenta um caso real em que aumentar a exposição de revelação explica parte da diferença de cor, sem demonstrar equivalência de detalhe. As imagens carecem de uma fotografia limpa de referência.

O primeiro replay físico registrou 32,41 s até observar a única publicação. A cópia e o enfileiramento levaram 36 ms. O worker mediu 22,825 s na fusão, 5,369 s na restauração, 0,769 s invocando a rede e 1,387 s na publicação. Duas repetições instrumentadas sobre os mesmos bytes levaram 27,39 e 26,09 s. As três publicaram o mesmo JPEG. A tela estava inativa na primeira, passou a ativa na segunda e estava ativa na terceira. A temperatura de bateria ficou entre 25,8 e 27,4 °C com estado térmico 0. O APK instalado tinha o mesmo SHA-256 do APK da série otimizada de 26/11. Esses replays começaram com a imagem já capturada e evidenciam um caso lento da fusão. Os dados não isolam a causa da variação. A [série fria e aquecida de disparos com prévia ativa](PHOTO_PERFORMANCE_S24.md) fornece a medição de uso da câmera.

## Reproduzir

No worktree, com as dependências Python da bancada, instalar a instrumentação field verificada. O replay no aparelho utiliza somente arquivos existentes. A linha de comando aceita o serial anunciado pelo ADB Wi-Fi e exige uma pasta de saída nova.

```powershell
& $python tools/calibration/paired_triplet.py $manifest --serial $serial --adb $adb --zoom 30 --crop 10.346219062805176 --out "$lab/triplet-final"
& $python tools/calibration/paired_triplet.py $manifest --replay "$lab/triplet-final" --zoom 30 --crop 10.346219062805176 --ev 1 --out "$lab/triplet-plus1"
```

A evidência no host fica em `../s24-qa/evolution-20261128/triplet-final/`, `triplet-worker-repeats/` e `triplet-proof-ev{0,1}/`. O relatório físico inclui o SHA-256 do JPEG `15e1c9a5ab887f87138a855f64945c2414edd0504f4099af7cecf3f1ca20bcaf`. Duas revelações independentes a +1 EV produziram o mesmo JPEG RAW, SHA-256 `92d77bbe7e93cdd2bbef2c2b1ceedf0d26f84609b55c6da13c87b2838b8b8f79`. As fotos permanecem no arquivo privado.
