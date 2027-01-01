/**
 * Thai Lottery Number Generator - Web Version
 *
 * The static page uses Math.random() for entertainment. Embedders can supply
 * their own number lists. This script includes no historical snapshot.
 */

class ThaiLotteryGenerator {
    constructor(historicalData = null) {
        this.historicalData = {};
        const fields = ["first", "second", "third", "fourth", "fifth", "near1", "last2", "last3f", "last3b"];
        for (const field of fields) {
            const values = historicalData?.[field]?.hot;
            if (!Array.isArray(values)) continue;
            // The short-prize helpers take the suffix of a pick and pad leading zeroes.
            const pattern = field.startsWith("last") ? /^\d{1,6}$/ : /^\d{6}$/;
            const hot = values.filter(value => typeof value === "string" && pattern.test(value));
            if (hot.length) this.historicalData[field] = {hot};
        }
        this.luckyNumbers = [
            "888888",  // 8 = prosperity
            "666666",  // 6 = smooth
            "777777",  // 7 = lucky
            "999999",  // 9 = long lasting
            "123456",  // Sequential
            "111111",  // Unity
            "555555",  // Wealth
        ];
    }

    get hasNumberLists() {
        return Object.keys(this.historicalData).length > 0;
    }

    generatePureRandom() {
        return {
            first: this.random6digit(),
            second: this.randomMultiple6digit(5),
            third: this.randomMultiple6digit(10),
            fourth: this.randomMultiple6digit(25),
            fifth: this.randomMultiple6digit(100),
            last2: this.random2digit(),
            last3f: this.random3digit(),
            last3b: this.random3digit(),
            near1: this.random6digit(),
            timestamp: new Date().toISOString(),
            mode: "pure_random",
        };
    }

    /**
     * Generate data-driven numbers (weighted by patterns)
     */
    generateDataDriven() {
        if (!this.hasNumberLists) return this.generatePureRandom();

        return {
            first: this.weightedRandom6digit("first"),
            second: this.weightedRandomMultiple(5, "second"),
            third: this.weightedRandomMultiple(10, "third"),
            fourth: this.weightedRandomMultiple(25, "fourth"),
            fifth: this.weightedRandomMultiple(100, "fifth"),
            last2: this.weightedRandom2digit("last2"),
            last3f: this.weightedRandom3digit("last3f"),
            last3b: this.weightedRandom3digit("last3b"),
            near1: this.weightedRandom6digit("near1"),
            timestamp: new Date().toISOString(),
            mode: "data_driven",
        };
    }

    /**
     * Generate Thai-aware numbers (lucky + data-driven)
     */
    generateThaiAware() {
        if (!this.hasNumberLists) return this.generatePureRandom();

        const today = new Date();
        const isAuspiciousDay = this.isThaiHoliday(today);

        const result = {
            timestamp: new Date().toISOString(),
            mode: "thai_aware",
            isAuspiciousDay: isAuspiciousDay,
        };

        if (isAuspiciousDay) {
            result.first = this.luckyOrRandom("first");
            result.second = this.luckyOrRandomMultiple(5, "second");
            result.third = this.luckyOrRandomMultiple(10, "third");
            result.fourth = this.luckyOrRandomMultiple(25, "fourth");
            result.fifth = this.luckyOrRandomMultiple(100, "fifth");
            result.last2 = this.luckyOrRandom2digit("last2");
            result.last3f = this.luckyOrRandom3digit("last3f");
            result.last3b = this.luckyOrRandom3digit("last3b");
            result.near1 = this.luckyOrRandom("near1");
            result.note = "Auspicious day - using lucky sequences";
        } else {
            const driven = this.generateDataDriven();
            result.first = driven.first;
            result.second = driven.second;
            result.third = driven.third;
            result.fourth = driven.fourth;
            result.fifth = driven.fifth;
            result.last2 = driven.last2;
            result.last3f = driven.last3f;
            result.last3b = driven.last3b;
            result.near1 = driven.near1;
            result.note = "Regular day - using data-driven patterns";
        }

        return result;
    }

    // Helper methods

    random6digit() {
        return String(Math.floor(Math.random() * 1000000)).padStart(6, "0");
    }

    random2digit() {
        return String(Math.floor(Math.random() * 100)).padStart(2, "0");
    }

    random3digit() {
        return String(Math.floor(Math.random() * 1000)).padStart(3, "0");
    }

    randomMultiple6digit(count) {
        const numbers = [];
        for (let i = 0; i < count; i++) {
            numbers.push(this.random6digit());
        }
        return numbers.join(",");
    }

    weightedRandom6digit(field) {
        // 40% from data, 60% random
        if (Math.random() < 0.4 && this.historicalData[field]) {
            const hot = this.historicalData[field].hot || [];
            if (hot.length > 0) {
                return hot[Math.floor(Math.random() * Math.min(10, hot.length))];
            }
        }
        return this.random6digit();
    }

    weightedRandom2digit(field) {
        // 30% from data, 70% random
        if (Math.random() < 0.3 && this.historicalData[field]) {
            const hot = this.historicalData[field].hot || [];
            if (hot.length > 0) {
                const num = hot[Math.floor(Math.random() * Math.min(5, hot.length))];
                return num.slice(-2).padStart(2, "0");
            }
        }
        return this.random2digit();
    }

    weightedRandom3digit(field) {
        // 30% from data, 70% random
        if (Math.random() < 0.3 && this.historicalData[field]) {
            const hot = this.historicalData[field].hot || [];
            if (hot.length > 0) {
                const num = hot[Math.floor(Math.random() * Math.min(5, hot.length))];
                return num.slice(-3).padStart(3, "0");
            }
        }
        return this.random3digit();
    }

    weightedRandomMultiple(count, field) {
        const numbers = [];
        for (let i = 0; i < count; i++) {
            numbers.push(this.weightedRandom6digit(field));
        }
        // Remove duplicates
        return [...new Set(numbers)].slice(0, count).join(",");
    }

    luckyOrRandom(field) {
        if (Math.random() < 0.15) {
            return this.luckyNumbers[Math.floor(Math.random() * this.luckyNumbers.length)];
        }
        return this.weightedRandom6digit(field);
    }

    luckyOrRandom2digit(field) {
        if (Math.random() < 0.15) {
            const lucky = this.luckyNumbers[Math.floor(Math.random() * this.luckyNumbers.length)];
            return lucky.slice(-2).padStart(2, "0");
        }
        return this.weightedRandom2digit(field);
    }

    luckyOrRandom3digit(field) {
        if (Math.random() < 0.15) {
            const lucky = this.luckyNumbers[Math.floor(Math.random() * this.luckyNumbers.length)];
            return lucky.slice(-3).padStart(3, "0");
        }
        return this.weightedRandom3digit(field);
    }

    luckyOrRandomMultiple(count, field) {
        const numbers = [];
        for (let i = 0; i < count; i++) {
            numbers.push(this.luckyOrRandom(field));
        }
        // Remove duplicates
        return [...new Set(numbers)].slice(0, count).join(",");
    }

    isThaiHoliday(date) {
        const thaiHolidays = [
            [1, 1],    // New Year
            [2, 26],   // Makha Bucha
            [4, 6],    // Chakri Day
            [4, 13],   // Songkran
            [4, 14],   // Songkran
            [4, 15],   // Songkran
            [5, 1],    // Labor Day
            [7, 28],   // King's Birthday
            [10, 13],  // King Bhumibol Day
            [10, 23],  // Chulalongkorn Day
            [12, 5],   // National Day
        ];

        const month = date.getMonth() + 1;
        const day = date.getDate();

        return thaiHolidays.some(([m, d]) => m === month && d === day);
    }

    /**
     * Get info about generator modes
     */
    getInfo() {
        const modes = {
            pure_random: {
                name: "Pure Random",
                description: "Random picks for entertainment only",
            },
        };
        if (this.hasNumberLists) {
            modes.data_driven = {
                name: "Data-Driven",
                description: "Mixes supplied number lists with random picks where available",
            };
            modes.thai_aware = {
                name: "Thai-Aware",
                description: "Also mixes in themed sequences on selected dates",
            };
        }
        return {modes};
    }
}

// Export for use
if (typeof module !== "undefined" && module.exports) {
    module.exports = ThaiLotteryGenerator;
}
