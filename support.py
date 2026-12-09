"""Known publisher routes and local program descriptions."""
import re


STORAGE_SUPPORT = (
    (("samsung",), "Samsung Magician", "https://semiconductor.samsung.com/consumer-storage/magician/"),
    (("seagate",), "Seagate 지원", "https://www.seagate.com/support/downloads/"),
    (("wdc", "western digital", "wd "), "Western Digital 지원", "https://support-en.wd.com/"),
    (("sandisk",), "SanDisk 지원", "https://support-en.sandisk.com/"),
    (("crucial", "micron"), "Crucial / Micron 지원", "https://www.crucial.com/support/storage-executive"),
    (("kingston",), "Kingston SSD Manager", "https://www.kingston.com/en/support/technical/ssdmanager"),
    (("sk hynix", "shpp"), "SK hynix SSD 지원", "https://ssd.skhynix.com/download/"),
    (("toshiba",), "Toshiba 저장장치 지원", "https://www.toshiba-storage.com/support/"),
    (("solidigm",), "Solidigm 지원", "https://www.solidigm.com/support-page.html"),
)

PROGRAMS = (
    ("nsight compute", "CUDA 프로그램의 GPU 사용과 성능 병목을 측정하는 개발 도구.", "NVIDIA 개발자 다운로드", "https://developer.nvidia.com/nsight-compute"),
    ("cuda toolkit", "GPU에서 실행되는 CUDA 프로그램을 개발하고 빌드하는 도구 모음.", "CUDA 공식 설치기", "https://developer.nvidia.com/cuda-downloads"),
    ("nvidia app", "GeForce 드라이버 다운로드와 게임·디스플레이 설정을 관리하는 앱.", "NVIDIA App", "https://www.nvidia.com/en-us/software/nvidia-app/"),
    ("hwinfo", "PC 부품 사양과 온도·전압 등 센서 정보를 확인하는 도구.", "HWiNFO 공식 다운로드", "https://www.hwinfo.com/download/"),
    ("cpu-z", "CPU·메인보드·메모리 모델과 동작 정보를 확인하는 도구.", "CPUID 공식 다운로드", "https://www.cpuid.com/softwares/cpu-z.html"),
    ("bandizip", "ZIP 등 압축 파일을 만들거나 푸는 프로그램.", "반디집 공식 다운로드", "https://www.bandisoft.com/bandizip/"),
    ("반디집", "ZIP 등 압축 파일을 만들거나 푸는 프로그램.", "반디집 공식 다운로드", "https://www.bandisoft.com/bandizip/"),
    ("7-zip", "7z·ZIP 등 압축 파일을 만들거나 푸는 프로그램.", "7-Zip 공식 다운로드", "https://www.7-zip.org/download.html"),
    ("miniconda", "Python 실행 환경과 패키지를 conda로 관리하는 경량 배포판.", "conda 업데이트 안내", "https://docs.conda.io/projects/conda/en/stable/commands/update.html"),
    ("temurin", "Java 프로그램을 실행하거나 개발할 때 쓰는 OpenJDK 배포판.", "Eclipse Adoptium 공식 다운로드", "https://adoptium.net/temurin/releases/"),
    ("icue", "Corsair 주변기기 설정과 조명을 관리하는 앱.", "Corsair 공식 다운로드", "https://www.corsair.com/us/en/s/downloads"),
    ("samsung magician", "지원되는 삼성 SSD의 상태와 펌웨어를 관리하는 앱.", "Samsung Magician", "https://semiconductor.samsung.com/consumer-storage/magician/"),
)


def program_support(name):
    # Match a keyword at a word start anywhere: real names carry a vendor prefix
    # ('NVIDIA CUDA Toolkit 13.4', 'Eclipse Temurin JDK ...').
    lower = str(name).casefold()
    return next((entry[1:] for entry in PROGRAMS if re.search(r"(?<!\w)" + re.escape(entry[0]), lower)), ("", "", ""))


def storage_support(disks):
    for disk in disks:
        name = str(disk.get("Model") or "모델 미확인")
        for keywords, title, url in STORAGE_SUPPORT:
            if any(keyword in name.casefold() for keyword in keywords):
                yield {"device": name, "current": disk.get("FirmwareRevision") or "펌웨어 미확인",
                       "title": title, "url": url, "note": "완제품용 모델은 PC 제조사 지원도 확인"}
                break


def program_purpose(item):
    registered = str(item.get("Comments") or "").strip()
    if registered:
        return registered
    return program_support(item.get("Name"))[0] or "등록된 용도 설명을 찾지 못했습니다."


def same_product_name(left, right):
    def normalize(name):
        return re.sub(r"\s+v?\d+(?:\.\d+)+(?:\s+.*)?$", "", name.casefold()).strip()
    return bool(left and right and normalize(left) == normalize(right))
