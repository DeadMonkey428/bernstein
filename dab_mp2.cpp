#include "raon_tuner.h"
#include "app_report.h"
#include <iostream>
#ifdef _WIN32
#include <io.h>
#include <fcntl.h>
#endif

class CoutMscObserver: public MscObserver {
    void mscData(const std::vector<uint8_t>& data) {
        for (auto i: data)
            std::cout << i; 
    }
};

void usage() {
  std::cout << "Usage: dab_mp2 frequency subchannel\n"
               "Examples: \n\n"
               "  dab_mp2 225648000 1 # Tune in to BBC Radio 1\n"
               "\n"
               "Arguments:\n"
               "  frequency\n"
               "     The dab frequency to tune in to in Hz. e.g 225648000\n"
               "  subchannel\n"
               "     The subchannel on the frequency to receive\n"
               "\n";
}

int main(int argc, char *argv[]) {
#ifdef _WIN32
    _setmode(_fileno(stdout), _O_BINARY); // ponytail: else every 0x0A gets a 0x0D prepended
#endif

    if(argc != 3) {
        usage();
        return EXIT_FAILURE;
    }

	RaonTunerInput *tuner = new RaonTunerInput();
    CoutMscObserver *mscObserver = new CoutMscObserver();
    FicCrcCounter fic;
    StatReporter stats(*tuner, fic);  // @STAT records for the app; no PAD for MP2 services
    DecoderStats none;
	tuner->initialize();
    tuner->tuneFrequency(atoi(argv[1]));
    tuner->openSubChannel(atoi(argv[2]));
    tuner->setMscObserver(mscObserver);

    while(1) {
        tuner->readData();
        stats.tick(none);
    }
	delete tuner;
    return EXIT_SUCCESS;
}
