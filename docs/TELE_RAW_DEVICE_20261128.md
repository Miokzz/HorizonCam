# Da saída do ISP RAW ao JPEG e validação do Noise2Noise no S24

Em 28/11/2026 foram instalados o APK de bancada e dois grafos com nomes e hashes independentes. O ensaio reutilizou quatro pares reais da tele física, duas imagens de detalhe e duas de campo uniforme. Cada entrada tem 9.980.928 fotossítios. Os arquivos originais estão preservados e as medições usam a imagem inteira. Resultados e imagens de conferência estão fora do repositório em `../s24-qa/evolution-20261128/`.

## Cópia para o codificador

O controle empacota três leituras de ByteBuffer por pixel em Java e chama Bitmap.setPixels por linha. A variante copia RGB888 diretamente para um Bitmap RGBA8888 reutilizável pela API NDK, respeita o stride, fixa alpha em 255 e libera os pixels antes de comprimir. Ambas utilizam o mesmo grafo FP32, fila OpenCL residente, encoder Android, qualidade 96 e publicação verificada de exatamente uma linha de teste. O caminho nativo ainda copia e expande três bytes em quatro. [Bitmap no Android NDK](https://developer.android.com/ndk/reference/group/bitmap)

| S24, dez imagens aquecidas por série | Conversão p50 / p95 ms | ISP → galeria p50 / p95 ms | Primeira imagem p50 ms¹ | Maior PSS amostrado KiB | Bateria °C |
|---|---:|---:|---:|---:|---:|
| Cópia NDK, primeira série | 27 / 39 | 532 / 554 | 703 | 391894 | 26,9 |
| Controle Java | 1817 / 1831 | 2335 / 2367 | 2558 | 389431 | 26,9 |
| Cópia NDK, repetição | 18 / 51 | 428 / 556 | 706 | 389338 | 28,4 |

¹ Dois processos frios por série. O intervalo começa com a fixture já carregada e o motor inicializado. Todos os tempos aquecidos usam a primeira entrada de detalhe. O pico de RSS reportado foi 451756 / 453804 / 336192 KiB na ordem da tabela. O contador de RSS no final do processo e o maior PSS coletado em vários instantes podem abranger fases diferentes. A repetição usou apenas a primeira fixture. Sem medidas de energia por trilho. A variação entre processos do ISP residente continua mensurável.

As três execuções produziram exatamente o JPEG `e256d89286e011348ce874be3cfb371881390d00f98137c5724aaa1a9332bdb7` para a entrada de detalhe. Os hashes RGB da primeira série NDK coincidiram com o controle Java nos quatro arquivos. A comparação adicional entre o **ISP** residente e C++/NEON com delegate GPU estrito percorreu 29.942.784 canais RGB por foto. As contagens de canais diferentes foram 359, 359, 339 e 339. O maior desvio foi 1 nível de 8 bits e o p95 foi 0 em todos os casos. A auditoria numérica desses quatro arquivos está encerrada. A [medição do disparo real na Foto automática](PHOTO_PERFORMANCE_S24.md) usa outro pipeline.

## Noise2Noise físico

O perfil `real-n2n` tem 6.388 parâmetros e 27.620 bytes, com SHA-256 LiteRT `d79454e26c6719c5a671ff49871cfaf589fac324294e57b4e839d287bada6464`. O treinamento anterior usou bursts HDR+ e avaliação em cena separada. O grafo canônico continua identificado separadamente. Os quatro pares Samsung serviram de teste de transferência. Foram executadas oito imagens aquecidas da primeira fixture e duas primeiras imagens em processos distintos por backend. As demais fixtures passaram por inferência para a avaliação de qualidade. [Ensaio de treinamento e divisão dos dados](OFFDEVICE_RAW_AI.md) · [Princípio Noise2Noise](https://proceedings.mlr.press/v80/lehtinen18a.html) · [Dados HDR+](https://hdrplusdata.org/dataset.html)

| Backend e operadores no acelerador | ISP p50 / p95 ms | CNN p50 ms | Primeira imagem p50 ms | RSS / maior PSS KiB |
|---|---:|---:|---:|---:|
| CPU XNNPACK, 0 de 4 | 1131 / 1133 | 891 | 1190 | 331952 / 261251 |
| GPU estrita, 4 de 4 | 669 / 1018 | 350 | 1099 | 354028 / 275903 |
| Qualcomm QNN, 4 de 4 | 1420 / 1466 | 795 | 1383 | 374472 / 268728 |

Em cada imagem a CPU foi comparada com o PyTorch que corresponde ao hash da exportação, usando o mesmo perfil de ruído e os halos reais. O erro linear máximo foi 5,97 × 10⁻⁸. A GPU ficou a até 7,46 × 10⁻⁸ da CPU e a até um nível no RGB revelado. O QNN chegou a 1,30 × 10⁻⁴ no sinal linear e quatro níveis no RGB, com p95 RGB zero. A temperatura de bateria amostrada foi 28,4 °C. A série curta deixa o desempenho térmico sustentado em aberto.

| Detalhe real | RAW sem denoise, MAD de luma | MHC + Wiener, MAD | Noise2Noise, MAD | Gradiente mediano de borda Wiener / rede |
|---|---:|---:|---:|---:|
| detail-a | 4,67 | 2,79 | 4,15 | 9,57 / 10,44 |
| detail-b | 4,72 | 2,86 | 4,16 | 9,84 / 10,77 |

O gradiente maior veio acompanhado de granulação e ruído de cor na inspeção de recortes nativos. As duas amostras de detalhe são repetições de cena, insuficientes para uma conclusão universal. O JPEG pareado apresenta superfície mais limpa, tonalidade diferente e contornos processados pelo ISP Samsung. O modelo reduz parte do ruído do RAW. O Wiener conserva a preferência para esses detalhes. A implantação da nova rede continua restrita à bancada.

## Reprodução

Utilizar uma pasta nova para cada coleta. Instalar com `raw_device_run.py install`, passando `--model` para o modelo canônico, `--n2n` para a exportação real e `--fixtures` para as entradas HRW1 verificadas. Informar o ADB e o serial antes do subcomando.

- Para a cópia A/B, usar `collect --implementation resident --isp-output rgb --modes gpu --measure-jpeg --repeats 10 --cold 2 --energy-seconds 0`. Alternar a opção `--native-bitmap`. Incluir `--all-rgb` nas séries usadas para auditoria pixel a pixel.
- Para a comparação com C++/NEON, coletar `--implementation native --modes gpu --all-rgb` e executar `raw_device_io.py compare-rgb` apontando para os dois diretórios de GPU e o mesmo manifesto de fixtures. O comparador verifica tamanho e digest de cada leitura antes de calcular as diferenças.
- Para o modelo treinado, usar `collect --implementation native --model-profile real-n2n --modes cpu gpu qnn --all-rgb --repeats 8 --cold 2 --energy-seconds 0`. Usar `raw_device_io.py score` com `--weights` e `--export-report` do treinamento real, o manifesto, a referência clássica e os três diretórios coletados.
- No host, oito repetições por variante reproduziram os quatro hashes do revelador C++ na RTX 5060. Na primeira entrada a GPU de desktop levou 5,05 / 5,46 ms p50 / p95 para revelação e leitura RGB de um Bayer já restaurado. Detalhes em [replay OpenCL de host](RAW_HOST_OPENCL.md).
